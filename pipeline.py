#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
绘本流水线 —— 大纲→分镜→提示词→生图→烙字汇出，一条龙脚本

用法（详见 使用说明.md）：
  python3 pipeline.py styles                       # 查看全部预设
  python3 pipeline.py fonts [书名]                 # 生成字体样张（挑字体用）
  python3 pipeline.py stylegrid                   # 生成风格对照图（挑画风用，6张图）
  python3 pipeline.py new [书名] [--style .. --palette .. --theme .. --structure .. --idea ".."]
  python3 pipeline.py storyboard 书名
  python3 pipeline.py props 书名 [--only 自行车] [--force]   # 可选：道具设定图（反复出现的物品每页一致）
  python3 pipeline.py prompts 书名
  python3 pipeline.py images 书名 [--only 3,7] [--mock]
  python3 pipeline.py assemble 书名
  python3 pipeline.py status 书名
"""
import argparse
import base64
import collections
import difflib
import io
import json
import random
import re
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.request
import unicodedata
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent

try:
    import yaml
except ImportError:
    sys.exit("缺少依赖：请先执行   pip3 install --user pyyaml")

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont
except ImportError:
    sys.exit("缺少依赖：请先执行   pip3 install --user pillow")

ARK_BASE = "https://ark.cn-beijing.volces.com/api/v3"
ZHIPU_BASE = "https://open.bigmodel.cn/api/paas/v4"

_SSLCTX = {"ctx": "unset"}
def _certifi_ctx():
    """certifi CA 上下文（懒加载）；macOS python.org 安装包常缺系统证书链"""
    if _SSLCTX["ctx"] == "unset":
        ctx = None
        try:
            import certifi
            ctx = ssl.create_default_context(cafile=certifi.where())
        except Exception:  # noqa: BLE001 —— certifi 未安装则维持默认
            ctx = None
        _SSLCTX["ctx"] = ctx
    return _SSLCTX["ctx"]

def http_open(req, timeout):
    """证书校验失败时自动改用 certifi 的 CA 重试一次"""
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.URLError as e:
        if "CERTIFICATE_VERIFY_FAILED" in str(e.reason):
            ctx = _certifi_ctx()
            if ctx is not None:
                return urllib.request.urlopen(req, timeout=timeout, context=ctx)
            raise urllib.error.URLError(
                f"{e.reason}；修复方法：①运行 macOS「安装证书」命令（Applications/Python 3.13/Install Certificates.command）"
                f"②或执行 pip3 install --user certifi ③若挂了代理(Clash等)需在系统里信任代理证书")
        raise

# ---------------------------------------------------------------- 基础工具

def info(msg):
    print(f"✓ {msg}")

def warn(msg):
    print(f"⚠ {msg}")

def die(msg):
    sys.exit(f"✗ {msg}")

def cfg_load():
    p = ROOT / "config.yaml"
    if not p.exists():
        die(f"找不到配置文件 {p}")
    return yaml.safe_load(p.read_text(encoding="utf-8"))

PRESET_ALIASES = {("themes", "认知启蒙"): "认识启蒙"}

PRESET_CN = {"styles": "画面风格", "palettes": "色系", "themes": "主题", "structures": "结构"}

def preset_load(kind, name, cfg=None, where=""):
    """kind: styles / palettes / themes / structures
    where: 这个名字是从哪里填进来的（填错时告诉用户去哪改）"""
    folder = ROOT / "presets" / kind
    name = PRESET_ALIASES.get((kind, name), name)      # 旧书里写的预设旧名自动映射到新名
    if name:
        p = folder / f"{name}.yaml"
        if p.exists():
            return yaml.safe_load(p.read_text(encoding="utf-8"))
        avail = preset_names(kind)
        msg = f"{PRESET_CN[kind]}预设「{name}」不存在"
        near = difflib.get_close_matches(str(name), avail, n=1, cutoff=0.3)
        if near:
            msg += f"（你是不是想填「{near[0]}」？）"
        msg += (f"\n  内置可选（共{len(avail)}个）：{' / '.join(avail)}"
                f"\n  想新增：复制 presets/{kind}/_模板.yaml，改文件名后填写"
                f"\n  修改位置：{where or 'books/书名/book.yaml 的 ' + kind + ' 一行，或 config.yaml 的 next_book'}")
        die(msg)
    return None

def preset_names(kind):
    """预设名=文件名（下划线开头的模板文件不算预设）"""
    return sorted(x.stem for x in (ROOT / "presets" / kind).glob("*.yaml") if not x.stem.startswith("_"))

def book_dir(name):
    return ROOT / "books" / name

def book_load(name):
    d = book_dir(name)
    y = d / "book.yaml"
    if not y.exists():
        die(f"书《{name}》不存在。先用  python3 pipeline.py new  创建（或 python3 pipeline.py status 查看已有书）")
    return yaml.safe_load(y.read_text(encoding="utf-8")), d

def _y(v):
    """单个值 → YAML 文本（自动加引号、不折行）"""
    s = yaml.safe_dump(v, allow_unicode=True, width=10 ** 6, default_flow_style=None, sort_keys=False).strip()
    return s[:-3].rstrip() if s.endswith("\n...") else s          # 单个值会在末尾多出一行“...”结束符，去掉

def _pad(s, width):
    """按显示宽度补空格（中文算两格），让行尾说明对齐"""
    w = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)
    return s + " " * max(1, width - w)

def book_dump(book):
    """book.yaml 全文：设置值 + 逐行填写说明。说明每次保存都重新生成，所以不会过期、也不会丢"""
    opts = {k: " / ".join(preset_names(k)) for k in ("styles", "palettes", "themes", "structures")}
    out = []

    def add(k, note):
        """一行：键: 值 + 对齐的行尾说明。缺失(None)的字段跳过不写，保证读回与原数据一致"""
        if book.get(k) is None:
            return
        v = _y(book[k])
        out.append(_pad(f"{k}: {v}", 46) + (f"# {note}" if note and "\n" not in v else ""))
    out += ["#" + "=" * 60,
            f"# 《{book.get('name', '')}》的设置 —— 每本书一份，随时可改（说明由脚本自动生成，重跑不会丢）",
            "# 改完要重跑哪一步：",
            "#   · style / palette / theme / structure → 重跑 prompts → images（旧图先移走）→ assemble",
            "#   · 反复出现的物品要每页长得一样 → props 生成道具设定图，再重跑 prompts → images",
            "#   · cover_title / cover_subtitle / text_pos / text_size / one_line → 只重跑 assemble",
            "#   · 其余项由脚本维护，不用改",
            "#" + "=" * 60]
    add("name", "书名=文件夹名（建好后不要改）")
    add("style", f"画面风格 │ 可选：{opts['styles']}")
    add("palette", f"色系 │ 可选：{opts['palettes']}")
    add("theme", f"主题 │ 可选：{opts['themes']}")
    add("structure", f"结构 │ 可选：{opts['structures']}")
    out.append("")
    add("cover_title", "封面主标题（候选见 prompts/封面标题候选.md）")
    add("cover_subtitle", "封面副标题（不要就留空 \"\"）")
    out += ["",
            "# 可选：手动指定某页文字位置（不写 = 全自动找空白处）。页码从 1 算起，封面是 1。",
            "# 位置码：tl左上  tc顶部居中  tr右上  ml左侧居中  mr右侧居中  bl左下  bc底部居中  br右下（封面只能 tl/tc/tr）",
            "# 写法示例（把下面三行开头的 # 去掉即生效）：",
            "# text_pos:",
            "#   2: tr",
            "#   5: bc",
            "# 可选：手动指定某页字号（text_size）或强制整句一行（one_line）。示例（去掉 # 生效）：",
            "# text_size:",
            "#   6: 大          # 可填 小 / 中 / 大，或数字（字号占图宽的比例，如 0.056）",
            "# one_line:",
            "#   - 6            # 该页整句一行；一行放不下时脚本自动把字号缩到刚好放下"]
    if book.get("text_pos"):
        out.append(f"text_pos: {_y(dict(book['text_pos']))}   # 已手动指定的页")
    if book.get("text_size"):
        out.append(f"text_size: {_y(book['text_size'])}   # 已手动指定的字号")
    if book.get("one_line"):
        out.append(f"one_line: {_y(book['one_line'])}   # 已强制一行的页")
    out += ["", "#" + "-" * 22 + " 以下由脚本自动维护，不用改 " + "-" * 22]
    add("idea", "建书时填的故事想法（脚本据此判断要不要带小布出场）")
    add("pages", "总页数（封面+故事页+封底）")
    add("story_pages", "故事页数")
    add("cost_confirmed", "生图前是否确认过费用（脚本自己记）")
    add("created", "创建时间")
    add("layout_seed", "版式种子：决定这本书的文字排法；想换排法执行 assemble --relayout")
    shown = {"name", "style", "palette", "theme", "structure", "cover_title", "cover_subtitle", "text_pos",
             "text_size", "one_line",
             "idea", "pages", "story_pages", "cost_confirmed", "created", "layout_seed"}
    for k, v in book.items():                               # 其余字段原样保留，不丢数据
        if k not in shown and v is not None:
            out.append(f"{k}: {_y(v)}")
    return "\n".join(out) + "\n"

def book_save(name, data):
    book_dir(name).joinpath("book.yaml").write_text(book_dump(data), encoding="utf-8")

# ---------------------------------------------------------------- 方向键菜单

def _readkey():
    import termios, tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
        if ch == "\x1b":
            ch2 = sys.stdin.read(1)
            if ch2 == "[":
                ch3 = sys.stdin.read(1)
                return {"A": "up", "B": "down"}.get(ch3, "")
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)

def arrow_menu(title, options, default=0):
    """上下箭头+回车选择，返回索引。非交互终端退化为数字输入。"""
    print(f"\n{title}（↑↓移动，回车确认）")
    if not sys.stdin.isatty():
        for i, o in enumerate(options, 1):
            print(f"  {i}. {o}")
        raw = input(f"输入序号（回车=默认{default+1}）: ").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return int(raw) - 1
        return default
    import termios
    sel = max(0, min(default, len(options) - 1))
    lines = len(options)
    print()

    def draw(first=False):
        if not first:
            sys.stdout.write(f"\x1b[{lines}A")
        for i, o in enumerate(options):
            cur = "\x1b[36m▸ \x1b[0m" if i == sel else "  "
            sys.stdout.write(f"\x1b[2K{cur}{o}\n")
        sys.stdout.flush()

    draw(first=True)
    termios_old = termios.tcgetattr(sys.stdin.fileno())
    try:
        while True:
            k = _readkey()
            if k == "up":
                sel = (sel - 1) % lines
                draw()
            elif k == "down":
                sel = (sel + 1) % lines
                draw()
            elif k in ("\r", "\n"):
                print()
                return sel
            elif k in ("\x03", "q"):  # Ctrl+C / q
                raise KeyboardInterrupt
    finally:
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, termios_old)

def confirm(question, yes=False):
    if yes:
        return True
    try:
        r = input(f"{question}（回车=确认 / q=取消）: ").strip().lower()
    except EOFError:
        return False
    return r != "q"

# ---------------------------------------------------------------- 字体

# 内置字体登记：名字（预设里填的就是它）→ (文件名匹配词, {"粗": 粗体文件的匹配词})。
# 匹配词必须足够具体：同一作者的多款字体（如 lxgw 的 文楷 / 975圆体 / 漫黑）靠它区分，不能互相误认
FONT_REGISTRY = {
    "霞鹜文楷":       (("lxgwwenkai", "霞鹜文楷"), {}),
    "思源黑体":       (("sourcehansans", "思源黑体", "notosanssc", "notosanscjk", "notosans"), {}),
    "站酷快乐体":     (("zcoolkuaile", "站酷快乐体"), {}),
    "站酷庆科黄油体":  (("zcoolqingke", "庆科黄油"), {}),
    "寒蝉全圆体":     (("chillroundf", "寒蝉全圆体"), {"粗": "bold"}),
    "霞鹜975圆体":    (("lxgw975yuan", "975圆体"), {"粗": "700w"}),
    "小赖字体":       (("xiaolai", "小赖字体"), {}),
    "悠哉字体":       (("yozai", "悠哉字体"), {}),
    "霞鹜漫黑":       (("lxgwmarkergothic", "霞鹜漫黑"), {}),
}
FONT_NAMES = " / ".join(FONT_REGISTRY)            # 写进各处「只能填」的说明里
_WEIGHT_WORDS = ("bold", "700w", "600w", "500w", "medium", "light", "heavy", "black", "lite")

_FONT_OK_CACHE = {}

def font_ok(path):
    """渲染级校验：能加载≠能画字。不完整的字体文件会渲染成空白，必须实测。"""
    key = str(path)
    if key in _FONT_OK_CACHE:
        return _FONT_OK_CACHE[key]
    ok = False
    try:
        f = ImageFont.truetype(str(path), 24)
        im = Image.new("L", (80, 40), 0)
        d = ImageDraw.Draw(im)
        d.text((2, 4), "测A8", font=f, fill=255)
        ok = im.getextrema()[1] > 30  # 有真实墨迹才算可用
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        warn(f"字体文件 {Path(path).name} 不完整或损坏（下载可能被中断），请重新下载覆盖")
    _FONT_OK_CACHE[key] = ok
    return ok

def find_font(font_name):
    """按名字找字体文件；名字后加「粗」（如 寒蝉全圆体粗）= 找该字体的粗体文件。找不到返回 None"""
    base, bold = font_name, None
    if font_name.endswith("粗") and font_name[:-1] in FONT_REGISTRY:
        base = font_name[:-1]
        bold = FONT_REGISTRY[base][1].get("粗")
        if not bold:
            return None
    keys = FONT_REGISTRY.get(base, ((base,),))[0]
    cands = [f for f in sorted((ROOT / "fonts").glob("*"))
             if f.suffix.lower() in (".ttf", ".otf") and any(k in f.name.lower() for k in keys) and font_ok(f)]
    if bold:
        cands = [f for f in cands if bold in f.name.lower()]
    else:                                         # 默认用常规字重；没有常规字重时才用别的
        cands = [f for f in cands if not any(w in f.name.lower() for w in _WEIGHT_WORDS)] or cands
    return cands[0] if cands else None

_GLYPH_SUB = {"·": "•・‧･"}      # 字体缺间隔号「·」时依次试这些替身（如站酷庆科黄油体只有「•」）

def has_glyph(font, ch):
    """字体里有没有这个字：拿它的点阵和 .notdef 方框、空白对比"""
    side = int(font.size * 1.7) + 24
    im = Image.new("L", (side, side), 0)
    d = ImageDraw.Draw(im)

    def key(c):
        d.rectangle((0, 0, side - 1, side - 1), fill=0)
        d.text((8, 8), c, font=font, fill=255)
        return im.tobytes()
    a = key(ch)
    return a.strip(b"\x00") != b"" and a != key("\u0378")

def fit_glyphs(text, font):
    """字体里没有的符号换成它有的近义符号（如 · → •），避免烙出方框"""
    for ch, alts in _GLYPH_SUB.items():
        if ch in text and not has_glyph(font, ch):
            for a in alts:
                if has_glyph(font, a):
                    return text.replace(ch, a)
    return text

def missing_glyphs(text, font):
    """text 里这个字体画不出的字（会显示成方框）"""
    return "".join(dict.fromkeys(c for c in text if not c.isspace() and not has_glyph(font, c)))

def load_font(path, size):
    """加载字体；文件缺失或损坏时返回 None（烙字优雅降级）"""
    if path is None:
        return None
    try:
        return ImageFont.truetype(str(path), int(size))
    except Exception as e:  # noqa: BLE001 —— 损坏/不完整字体文件
        warn(f"字体 {path.name} 加载失败（文件可能不完整），该处烙字已跳过：{e}")
        return None

def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))

# ---------------------------------------------------------------- LLM（文字）

def llm_provider(cfg):
    if (cfg.get("api", {}).get("ark") or "").strip():
        return "ark"
    if (cfg.get("api", {}).get("zhipu") or "").strip():
        return "zhipu"
    return None

def ark_base(cfg):
    """API 接入地址：普通Key→/api/v3；Agent Plan的Key→/api/plan/v3（config 的 api_base）"""
    return (cfg.get("api_base") or ARK_BASE).strip().rstrip("/")

def llm_chat(cfg, system, user, timeout=180):
    """调用文字模型；失败时打印中文诊断并返回 None（调用方自动降级手动模式）"""
    prov = llm_provider(cfg)
    base = ark_base(cfg)
    if prov == "ark":
        url = f"{base}/chat/completions"
        key = cfg["api"]["ark"].strip()
        model = (cfg.get("text_model") or "doubao-seed-2.1-lite").strip()
    elif prov == "zhipu":
        url = f"{ZHIPU_BASE}/chat/completions"
        key = cfg["api"]["zhipu"].strip()
        model = "glm-4.7-flash"
    else:
        return None
    body = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with http_open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8")[:600]
        except Exception:  # noqa: BLE001 —— 读取错误体失败时退回reason
            detail = e.reason
        warn(f"文字模型 API 返回错误（HTTP {e.code}）：{detail}")
        if e.code == 401:
            warn("排查：服务端不认识这把Key → ①确认用的是「API Key 管理」生成的 ark- 开头的Key"
                 "（Agent Plan/其他产品的Key不能直接调方舟推理接口）②检查粘贴是否完整无空格 ③Key是否已被删除")
        elif e.code in (400, 404):
            warn(f"排查：模型「{model}」可能不存在或未开通 → 控制台「开通管理」确认并开通，"
                 f"再把 config.yaml 的 text_model 换成控制台显示的模型ID（可先跑 python3 pipeline.py check 查看可用模型）")
        elif e.code == 429:
            if "SetLimitExceeded" in detail or "Safe Experience" in detail:
                warn("排查：该模型的「安全体验模式」体验额度已用完，服务被暂停 → "
                     "控制台「开通管理」找到该模型，调整或关闭安全体验模式后重试")
            else:
                warn("排查：频率/额度限制 → 稍后重试，或检查账户余额与免费额度")
        return None
    except urllib.error.URLError as e:
        warn(f"网络错误，连不上模型服务：{e.reason} → 排查：网络/代理/防火墙")
        return None
    except Exception as e:  # noqa: BLE001 —— 返回结构异常等
        warn(f"文字模型调用异常：{e}（可能是返回结构不兼容，检查模型ID是否填错）")
        return None

# ---------------------------------------------------------------- 生图（Ark Seedream）

def _data_uri(path: Path):
    raw = path.read_bytes()
    mime = "image/jpeg" if path.suffix.lower() in (".jpg", ".jpeg") else "image/png"
    if len(raw) > 10 * 1024 * 1024:  # 超10MB自动压缩
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        im.thumbnail((2048, 2048))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        raw, mime = buf.getvalue(), "image/jpeg"
        info(f"参考图 {path.name} 已自动压缩至 {len(raw)//1024}KB")
    return f"data:{mime};base64," + base64.b64encode(raw).decode()

def ark_image_once(cfg, prompt, ref_paths=(), timeout=300, size=None):
    """单次生图调用；返回 (图片bytes, None) 或 (None, 错误消息)"""
    body = {
        "model": (cfg.get("image_model") or "").strip(),
        "prompt": prompt,
        "watermark": False,
        "response_format": "b64_json",
        "size": (size or (cfg.get("image_size") or "1536x2048")).strip(),
    }
    if ref_paths:
        body["image"] = [_data_uri(p) for p in ref_paths]
    req = urllib.request.Request(
        f"{ark_base(cfg)}/images/generations",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {cfg['api']['ark'].strip()}",
                 "Content-Type": "application/json"})
    try:
        with http_open(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        return base64.b64decode(data["data"][0]["b64_json"]), None
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8")[:400]
        except Exception:  # noqa: BLE001
            detail = e.reason
        return None, f"HTTP {e.code}：{detail}"
    except Exception as e:  # noqa: BLE001 —— 网络/解析类异常
        return None, str(e)

def gen_image(cfg, prompt, ref_paths=()):
    last = None
    for attempt in range(1, 4):
        raw, err = ark_image_once(cfg, prompt, ref_paths)
        if raw:
            return raw
        last = err
        if "SetLimitExceeded" in err or "Safe Experience" in err or "安全体验" in err:
            die(f"生图被暂停：{err}\n"
                f"→ 这是方舟新账号的「安全体验模式」消费保护：该模型的体验额度已用完，服务自动暂停（不是Key或代码问题）。\n"
                f"→ 解决：火山方舟控制台 console.volcengine.com/ark → 「开通管理」→ 找到模型 {cfg.get('image_model')} →\n"
                f"   调整或关闭「安全体验模式」（关闭后按量计费，注意账户余额），然后重新执行 images 命令。")
        warn(f"第{attempt}次生成失败：{err}，重试中…")
        time.sleep(5 * attempt)
    die(f"生图连续失败：{last}\n"
        f"排查：①401=Key类型与接入地址没配对：Agent Plan 的 Key 必须把 config.yaml 的 api_base 设为\n"
    f"   https://ark.cn-beijing.volces.com/api/plan/v3（普通Key则留空）；同时检查Key是否粘贴完整\n"
        f"②控制台「开通管理」确认已开通生图模型（当前ID：{cfg.get('image_model')}），并把 image_model 换成控制台显示的ID\n"
        f"③安全体验模式额度用完会报 SetLimitExceeded → 去开通管理调整/关闭\n"
        f"④先跑 python3 pipeline.py check 自检")

# ---------------------------------------------------------------- 提示词模板

def outline_prompt(book, theme, chars_txt, idea):
    return f"""你是资深儿童绘本作者。请为一本儿童绘本写故事大纲。
主题方向：{theme['name']} —— {theme['desc']}
故事节奏要求：{theme['rhythm']}
角色设定：{chars_txt}
页数：共{book['pages']}页（第1页封面、第2~{book['pages']-1}页故事、第{book['pages']}页封底）
目标读者：{theme.get('age', '3-6')}岁儿童
用户想法：{idea or '（无，请围绕主题方向原创一个新故事）'}

输出Markdown，包含三部分：
1. 书名候选：3个，可爱好记
2. 一句话简介：20字以内
3. 逐页大纲：共{book['pages']}行，每行格式「第N页｜场景｜发生了什么｜情绪」，第1页写封面的画面构想，最后一页写封底
要求：语言温暖治愈、不说教；角色名字可自拟（也可用上面的角色）"""

def storyboard_prompt(book, theme, outline):
    n = book["pages"]
    return f"""基于下面的大纲，输出分镜表，供逐页画图使用。

输出两部分：
1. 一个Markdown表格，共{n}行，列依次为：页码|场景|人物动作与表情|本页情绪|配文
2. 表格后面单独一节，标题固定写「## 关键道具」：列出会在2个及以上页面出现、形象需要前后一致的物品
   （例如自行车、雨伞、小书包；没有这类物品就只写一行「无」）。每个道具一行，格式「- 道具名｜固定外观描述」，
   固定外观描述写清颜色、形状和最有辨识度的细节（30字以内）；道具名要具体（写「自行车」，不要只写「车」）

表格要求：
- 「页码」列必须填数字1、2、3…（第1行封面填1，最后一行封底填{n}），不要在页码列写「封面」或「封底」字样
- 第1行是封面（场景写封面画面构想），第{n}行是封底，中间{book['story_pages']}行按大纲推进故事
- 「场景」写清地点和画面要素（人物在哪里、周围有什么），越具体越适合画图
- 「人物动作与表情」写具体动作和微表情（例：蹲下摸花瓣，眼睛湿湿的）
- 表格里凡是出现关键道具的页面，都必须原样带上它的固定外观描述（一字不差），这样每页画出来才一样
- 「配文」：{theme['caption_style']}

大纲如下：
{outline}"""

def cognitive_outline_prompt(book, theme, idea):
    sp = book["story_pages"]
    n = book["pages"]
    if sp >= 6:
        body_rule = f"第2~{n-3}页一页一物（共{sp-2}个认知对象，同属所选主题）；第{n-2}页为找一找互动页（把本册6~8件物品铺满画面，配文提出找一个）；第{n-1}页为复习网格页（全部对象小图墙）"
    else:
        body_rule = f"第2~{n-1}页一页一物（共{sp}个认知对象，一物不落全部放进来）"
    return f"""请设计一本认知启蒙绘本的内容框架（重点是认知对象清单，不是故事）。
主题方向：{theme['name']} —— {theme['desc']}
内容节奏：{theme.get('rhythm', '（无）')}
用户想法：{idea or '（无，请自动选择一个适合0-3岁的认知主题，如：香甜水果/可爱动物/数字1到10/我的小表情/身体做动作，整本只围绕这一个主题）'}

结构（共{n}页）：第1页封面；{body_rule}；第{n}页封底（温馨收尾+亲子使用提示画面）。

输出Markdown三部分：
1. 书名候选：3个（可带"认知"/"双语"字样）
2. 一句话简介：20字以内
3. 逐页大纲：共{n}行，每行「第N页｜认知对象｜画面与背景描述｜画面要点｜配文」
   封面行写「认知对象不规则环绕主角」的构图构想（不要网格墙）；认知对象的画面描述要写清主体长什么样、背景是什么颜色（背景色铺满整个画面；不要写“留白边/白边/边框”，画面必须满版）；
   配文要求：{theme['caption_style']}"""

def game_outline_prompt(book, theme, idea):
    sp = book["story_pages"]
    n = book["pages"]
    pairs = sp // 2
    return f"""请设计一本猜猜看游戏互动绘本的内容框架（谜题清单，不是故事）。
主题方向：{theme['name']} —— {theme['desc']}
内容节奏：{theme.get('rhythm', '（无）')}
用户想法：{idea or '（无，请自动选择适合2-4岁的谜底组，谜底之间要有反差萌，例如：条纹毯子→老虎、长长的鼻子→大象、圆滚滚带刺→刺猬）'}

结构（共{n}页）：第1页封面即谜题（某谜底主体的极限特写+问号氛围）；
第2~{n-1}页为{pairs}组「猜页→答页」配对（每两页一组）：
机制混排要求——局部猜整体（只露尾巴/耳朵/鼻子）、纹理花纹猜主人（如放大虎皮毯子花纹→揭晓是老虎）、
放大猜原物（微距局部→全景）至少各出现一次，可加一个错误选项问答；
第{n}页封底（全部谜底大合影+「你猜对了几个？」的庆祝画面）。

关键设计规则：每组配对中，猜页与答页必须是**同一个主体**，位置和朝向一致，只变缩放（猜页裁切特写、答页完整全景）。

输出Markdown三部分：
1. 书名候选：3个（带"猜猜看"/"是谁"字样更佳）
2. 一句话简介：20字以内
3. 逐页大纲：共{n}行，每行「第N页｜类型(猜/答)｜画面描述｜提问或揭晓语｜配文」
   配文要求：{theme['caption_style']}"""

def cognitive_storyboard_prompt(book, theme, outline):
    n = book["pages"]
    return f"""基于下面的认知绘本大纲，输出逐页分镜表，供逐页画图使用。

格式要求：
- 一个Markdown表格，共{n}行，列依次为：页码|认知对象|画面与背景描述|画面要点|配文
- 「页码」列必须填数字1、2、3…{n}（第1行封面填1，最后一行封底填{n}），不要在页码列写「封面」或「封底」字样
- 第1行封面（认知对象列填「封面·对象环绕主角」）、第{n}行封底，中间按大纲推进
- 「画面与背景描述」写清主体长什么样、背景是什么颜色（主体约占画面55%~70%；背景色一直铺到画面四边，画面满版——绝对不要写“留白边”“白边”“边框”“相框”之类的要求）
- 「画面要点」写主体最需要突出的特征（颜色/形状/纹理）
- 「配文」：{theme['caption_style']}

大纲如下：
{outline}"""

def game_storyboard_prompt(book, theme, outline):
    n = book["pages"]
    return f"""基于下面的猜猜看游戏绘本大纲，输出逐页分镜表，供逐页画图使用。

格式要求：
- 一个Markdown表格，共{n}行，列依次为：页码|类型|画面描述|提问或揭晓语|配文
- 「页码」列必须填数字1、2、3…{n}（第1行封面填1，最后一行封底填{n}）；「类型」列只填 猜 或 答
- 「类型」只能填：猜 或 答（每组配对先猜后答）
- 猜页「画面描述」写清：露的是哪个局部、怎么裁切（主体极限特写、边缘裁出画面、不露全貌）
- 答页「画面描述」写清：与猜页同一主体、位置朝向一致、缩小至完整可见（约占55%）、周围简单场景元素
- 「配文」里用【】包住关键词（猜页包住提问的对象，答页包住揭晓的答案），例：这是【奶油蛋卷】吗？——排版时会把【】里的词放大突出
- 所有画面都是满版构图（背景色铺到画面四边），不要写“留白边/白边/边框”
- 「配文」：{theme['caption_style']}

大纲如下：
{outline}"""

def cover_title_prompt(book, theme, outline_head):
    formulas = "\n".join(f"- {f}" for f in theme.get("cover_formulas", []))
    return f"""根据这本儿童绘本的大纲，按小红书爆款笔记封面标题的套路，写5个候选封面主标题。
要求：每个不超过20字，吸睛但不标题党，直击家长痛点或好奇。
可参考这些公式（不必照搬）：
{formulas}

故事简介与大纲开头：
{outline_head}

输出：每行一个标题，不要编号、不要解释。"""

GENERIC_TAGS = ["儿童绘本", "亲子共读", "绘本推荐", "亲子阅读", "童书推荐", "育儿好物"]

def note_copy_prompt(book, theme, outline_head, sample_captions):
    tags = "、".join(theme.get("tags", []) + GENERIC_TAGS)
    return f"""根据这本儿童绘本的大纲与配文，写 **3个不同角度** 的小红书发布文案完整方案：
方案一（痛点数字型）、方案二（情绪共鸣型）、方案三（悬念承诺型）。

每个方案都要独立完整、可直接复制发布，包含：
1. 标题：不超过20字，吸睛但不标题党
2. 正文：120~200字，分段带emoji——开头钩子（戳家长痛点）→ 绘本介绍（2~3句，不剧透结局）→ 孩子的收获（1~2点，不说教）→ 互动提问引导评论
3. 话题标签：8~10个。必须从下面这些里选，可另补1~2个更精准的：
{tags}

绘本大纲开头：
{outline_head}

内页配文示例：
{sample_captions}

输出Markdown：三个小节，标题分别为「## 方案一 · 痛点数字型」「## 方案二 · 情绪共鸣型」「## 方案三 · 悬念承诺型」，
每节内含「标题：」「正文：」「标签：」三行/段。"""

def _outline_bits(outline):
    """从大纲里提取书名候选与一句话简介"""
    m = re.findall(r"《(.+?)》", outline or "")
    name = m[0] if m else ""
    intro = ""
    lines = [ln.strip() for ln in (outline or "").splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        if "简介" in ln and i + 1 < len(lines):
            intro = lines[i + 1].lstrip("#").strip()
            break
    if not intro:
        for ln in lines:
            if not ln.startswith("#") and not re.match(r"^\d+\.", ln) and "页" not in ln[:6]:
                intro = ln
                break
    return name, intro

def compose_note_variants(book, theme, outline, rows):
    """无Key时：用书里真实素材（书名候选/简介/配文）拼装3个完整可复制的文案方案"""
    o_name, intro = _outline_bits(outline)
    bookname = o_name or book["name"]
    caps = [r.get("caption_plain", r.get("caption", "")) for r in rows if r.get("caption")]
    quote = "\n".join(f"「{c}」" for c in caps[:3]) or "「慢慢来，真的可以」"
    scene = theme.get("note_scene", "睡前")
    hooks = theme.get("note_hooks") or ["这本书真的治愈到我。"]
    gain = theme.get("note_gain", "")
    cta = theme.get("note_cta", "你家娃最近的小事是什么？评论区聊聊👇")
    tags = " ".join("#" + t for t in (theme.get("tags") or []) + GENERIC_TAGS)
    age = theme.get("age", "3-6")
    titles = [f"这本绘本，请一定在{scene}读",
              f"读完《{bookname}》，娃说：还要再读一遍",
              f"{age}岁{theme['name']}启蒙，就从这本开始"]
    angles = ["悬念承诺型", "情绪共鸣型", "身份承诺型"]
    variants = []
    for i, (t, ang) in enumerate(zip(titles, angles)):
        body = (f"{hooks[i % len(hooks)]}\n\n"
                f"最近和娃一起读了《{bookname}》" + (f"：{intro}" if intro else "") + "\n\n"
                f"书里我最喜欢的几句：\n{quote}\n\n{gain}\n\n{cta}")
        variants.append((ang, t, body, tags))
    return variants

def build_page_prompt(row, style, palette, chars_block, cfg, kind="story", idx=0, total=0, theme=None, props_block=""):
    """row: 分镜行dict；kind: cover/story/back；theme.kind: story/cognitive/game；props_block: 本页的【道具一致性】块"""
    parts = []
    tk = (theme or {}).get("kind", "story")
    if kind == "cover":
        parts.append(f"【画风】{style['style_prompt']}")
        parts.append(f"【配色要求】{palette['prompt_fragment']}")
        if chars_block:
            parts.append(chars_block)
        if props_block:
            parts.append(props_block)
        scene = row.get("scene") or "童话花园，主角站在中央"
        if tk == "cognitive":
            scene = row.get("scene") or "本主题代表物大小错落、不规则地环绕在画面主体周围"
            parts.append(f"""【当前页场景】绘本封面：{scene}。
认知对象大小错落、自然散落、不规则排布（不要网格墙、不要整齐对齐的表格感）；画面上方约三分之一保持简洁（少放物件、背景色自然延伸），便于后期排标题。""")
        elif tk == "game":
            scene = row.get("scene") or "某个谜底主体的极限特写只露局部，配大问号氛围"
            parts.append(f"""【当前页场景】绘本封面（封面即谜题）：{scene}。
不露出答案全貌，悬念感强；画面上方约三分之一保持简洁，便于后期排标题。""")
        else:
            parts.append(f"""【当前页场景】绘本封面：{scene}。
主体人物位于画面中下方居中，完整清晰；画面上方约三分之一为柔和底色或淡色天空、保持简洁，便于后期排标题。""")
        parts.append(f"【构图要求】竖版3:4构图，儿童绘本封面，主体居中；背景色必须一直铺到画面四条边（满版），不要白边、不要边框、不要相框/卡片式留边。")
        if row.get("action"):
            parts.append(f"【画面细节】{row['action']}（封面上的物件/主体必须严格按此描述，不要替换成别的东西）")
        if (theme or {}).get("cover_hint"):
            parts.append(f"【封面特别要求】{theme['cover_hint']}")
        parts.append("""【禁止事项】
不要改变人物发型、服装、配色和身体比例。
不要出现任何文字、字母、水印、Logo（画面上方的简洁区域也不要写字）。
不要出现多余手指、畸形肢体或重复人物。""")
    elif kind == "back":
        parts.append(f"【画风】{style['style_prompt']}")
        parts.append(f"【配色要求】{palette['prompt_fragment']}")
        if chars_block:
            parts.append(chars_block)
        if props_block:
            parts.append(props_block)
        scene = row.get("scene") if row and row.get("scene") else "童话花园全景，主角小小背影挥手告别"
        parts.append(f"""【当前页场景】绘本封底：{scene}。画面简洁疏朗、安静温馨，元素不多。""")
        parts.append("【构图要求】竖版3:4构图，画面简洁疏朗；背景色必须一直铺到画面四条边（满版），不要白边、不要边框、不要相框/卡片式留边。")
        if row.get("action"):
            parts.append(f"【画面细节】{row['action']}（按此描述绘制封底画面）")
        parts.append("【禁止事项】不要出现任何文字、字母、水印、Logo；不要复杂构图。")
    else:
        parts.append(f"【画风】{style['style_prompt']}")
        parts.append(f"【配色要求】{palette['prompt_fragment']}")
        if chars_block:
            parts.append(chars_block)
        if props_block:
            parts.append(props_block)
        if tk == "cognitive":
            parts.append(f"【认知主体】{row.get('scene', '')}（画面焦点）")
            extra = f" {row.get('action', '')}" if row.get("action") else ""
            if chars_block:
                parts.append(f"""【画面与背景】{extra.strip()}。认知对象居中占画面约55%，小布作为认知伙伴出现在旁边轻互动（伸手触摸/指着/惊喜表情），水果或认知对象仍是画面焦点；画面简洁，背景是干净的纯色或柔和渐变色，一直铺到画面四边（不要白边）。""")
            else:
                parts.append(f"""【画面与背景】{extra.strip()}。主体居中，占画面约70%，背景是浅色纯色或柔和渐变色、极简干净，并且一直铺到画面四边（不要白边、不要相框式留边）；除主体及其自然陪衬外，不出现无关物品。""")
            if row.get("mood"):
                parts.append(f"【画面要点】{row['mood']}（主体最需要突出的特征）")
            parts.append("【构图要求】竖版3:4构图，一页只传递一个认知信息，主体突出醒目、特征清晰。")
            parts.append("""【禁止事项】
不要出现文字、字母、水印、Logo（配文由后期排版）。
不要杂乱背景或多个无关物品。
不要把主体画得太小或偏到角落。""")
        elif tk == "game":
            is_guess = "答" not in (row.get("scene") or "")
            if is_guess:
                parts.append("【当前页谜题】猜页：画面只露出谜底的特征局部，制造悬念")
                extra = row.get("action", "")
                parts.append(f"""【画面与背景】{extra}。主体极限特写并裁出画面边缘，只露出特征局部（花纹/尾巴/影子/局部轮廓），不露出能直接认出答案的全貌；背景纯色极简、铺满整个画面（不要白边）。""")
            else:
                parts.append("【当前页揭晓】答页：与猜页同一主体的完整全景，制造揭晓惊喜")
                extra = row.get("action", "")
                parts.append(f"""【画面与背景】{extra}。与猜页同一主体：颜色、花纹、位置和朝向完全一致，缩小至完整可见（约占画面55%），周围加入简单场景元素制造揭晓感。""")
            if row.get("mood"):
                parts.append(f"【文字呼应】{row['mood']}（这句话由后期烙字，画面里不要画文字）")
            parts.append("【构图要求】竖版3:4构图，构图简洁，焦点唯一。")
            ban = "不要露出答案全貌或给出过多提示。" if is_guess else "不要改变主体的颜色、花纹和特征（必须与猜页完全一致）。"
            parts.append(f"""【禁止事项】
不要出现文字、字母、水印、Logo（配文由后期排版）。
{ban}""")
        else:
            parts.append(f"【当前页场景】{row.get('scene', '')}")
            mood = row.get("mood", "")
            parts.append(f"【人物动作和情绪】{row.get('action', '')}" + (f"；整体情绪基调：{mood}" if mood else ""))
            parts.append(f"""【构图要求】竖版3:4构图，完整展示故事场景，人物清晰，背景有层次，画面下缘预留少量文字排版空间。""")
            parts.append(f"""【禁止事项】
不要改变人物发型、服装、配色和身体比例。
不要出现文字、字母、水印、Logo。
不要出现多余手指、畸形肢体或重复人物。""")
    parts.append("【画幅规则】背景色必须一直铺到画面四条边（满版），不要白边、不要边框、不要相框/卡片式留边——图片要直接铺满小红书画面。")
    return "\n\n".join(parts)

# ---------------------------------------------------------------- 分镜解析

def parse_storyboard(md_text, expect_pages):
    rows = []
    for line in md_text.splitlines():
        s = line.strip()
        if s.startswith("|") and s.endswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if (len(cells) >= 2 and not set(cells[0]) <= set(":- ")
                    and "页码" not in cells[0] and "序号" not in cells[0]):
                rows.append(cells)
    if not rows:
        return []
    out = []
    for idx, cells in enumerate(rows, start=1):
        num = re.findall(r"\d+", cells[0])
        page = int(num[0]) if num else idx  # 页码列写「封面/封底」等文字时按行序编号
        c = (cells + ["", "", "", "", ""])[:5]
        out.append(dict(page=page, scene=c[1], action=c[2], mood=c[3], caption=c[4],
                        caption_plain=c[4].replace("【", "").replace("】", "")))
    out.sort(key=lambda r: r["page"])
    if len(out) != expect_pages:
        warn(f"分镜表解析到 {len(out)} 行（结构期望 {expect_pages} 行），将按实际行数处理")
    return out

# ---------------------------------------------------------------- 道具一致性（反复出现的物品每页长得一样）

IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp")
_PROP_SKIP = {"无", "暂无", "没有", "（无）", "无。"}
def _is_prop_head(s):
    """这一行是不是「关键道具」小节的标题：## 关键道具 / **关键道具** / 关键道具： / 关键道具清单"""
    core = s.strip("*# \t").rstrip("：:").strip()
    if not core or len(s) > 24 or "道具" not in core or any(c in core for c in "|｜：:"):
        return False
    return s.startswith(("#", "*")) or s.rstrip().endswith(("：", ":")) or len(core) <= 8

def _rel(path):
    """给用户看的路径：在项目目录内就显示相对路径"""
    try:
        return str(Path(path).relative_to(ROOT))
    except ValueError:
        return str(path)

def parse_props(sb_text):
    """读分镜表里的「关键道具」清单 → [(道具名, 固定外观描述)]。
    认这些写法：标题行「## 关键道具」「**关键道具**」「关键道具：」；条目「- 名字｜描述」「- 名字：描述」或表格行"""
    lines = (sb_text or "").splitlines()
    start = next((i for i, ln in enumerate(lines) if _is_prop_head(ln.strip())), None)
    if start is None:
        return []
    out = []
    for ln in lines[start + 1:]:
        s = ln.strip()
        if not s:
            continue
        if re.match(r"^#{1,6}\s", s) or (re.match(r"^\*\*[^*]+\*\*[：:]?\s*$", s) and "道具" not in s):
            break                                  # 到下一节了
        if s.startswith("|") and s.endswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if len(cells) < 2 or set(cells[0]) <= set(":- ") or \
                    set(cells) & {"道具", "道具名", "名称", "物品", "外观", "描述", "固定外观", "固定外观描述", "固定描述"}:
                continue                              # 表头行、分隔行
            name, desc = cells[0], cells[1]
        else:
            s = re.sub(r"^(?:[-*•·]+|\d+[.、)）]|[（(]\d+[)）])\s*", "", s)
            m = re.match(r"^([^：:|｜]+)[：:|｜]\s*(.+)$", s)
            if m:
                name, desc = m.group(1).strip(), m.group(2).strip()
            elif len(s) <= 8:
                name, desc = s, ""                 # 只有名字、没有描述
            else:
                continue                          # 一整句话，不是条目
        name = name.strip("「」“”\"' ")
        if (not name or name in _PROP_SKIP or len(name) > 16 or len(name) < 2
                or re.search(r"[。，；、！？,.!?;\s]", name)):   # 带标点或空格的“名字”其实是一句话
            continue
        out.append((name, desc.rstrip("。；;")))
    return out

def book_props(d, sb_text):
    """这本书的全部道具 → {道具名: 固定外观描述}：分镜表里的清单 + props/ 里手动放进来的设定图（文件名=道具名）"""
    props = dict(parse_props(sb_text))
    pdir = d / "props"
    if pdir.exists():
        for f in sorted(pdir.iterdir()):
            if f.suffix.lower() in IMG_EXTS and f.stem not in props:
                props[f.stem] = ""
    return props

def prop_file(d, name):
    """道具名 → props/ 里的设定图文件（没有返回 None）"""
    pdir = d / "props"
    if not pdir.exists():
        return None
    return next((f for f in sorted(pdir.iterdir()) if f.stem == name and f.suffix.lower() in IMG_EXTS), None)

def props_on_page(props, text):
    """这段文字里提到了哪些道具（单字名太容易误匹配，不参与识别）"""
    return [n for n in props if len(n) >= 2 and n in (text or "")]

def prop_block(d, props, names, char_img):
    """逐页提示词里的【道具一致性】块；names=本页提到的道具，char_img=这一页是否上传了角色设定图"""
    if not names:
        return ""
    items = [f"- {n}：{props[n] or '（以道具设定图为准）'}"
             + ("（见道具设定图）" if prop_file(d, n) else "（没有设定图，严格按这段描述画，每页一致）")
             for n in names]
    order = (["图1=角色设定表"] if char_img else []) + \
            [f"图{(2 if char_img else 1) + k}={n}设定图" for k, n in enumerate(n for n in names if prop_file(d, n))]
    return ("【道具一致性】下面这些是反复出现的关键道具，必须每一页都长得一样：\n" + "\n".join(items)
            + ("\n参考图顺序：" + "；".join(order) + "。" if order else ""))

def want_char_refs(style, blob, cfg):
    """这本书生图时要不要上传角色设定图：风格默认需要，或书里（想法/大纲）提到了配置里的角色"""
    return bool(style.get("needs_refs")) or any(c in (blob or "") for c in (cfg.get("characters") or {}))

# ---------------------------------------------------------------- 命令：check

def ark_list_models(cfg):
    """尝试列出该Key可用的模型ID，失败则给控制台指引"""
    req = urllib.request.Request(
        f"{ark_base(cfg)}/models",
        headers={"Authorization": f"Bearer {cfg['api']['ark'].strip()}"})
    try:
        with http_open(req, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
        ids = [m.get("id", "") for m in data.get("data", []) if m.get("id")]
        if ids:
            warn("该 Key 当前可用的模型ID（可直接填进 config.yaml）：")
            for i in ids:
                print(f"    {i}")
        else:
            warn("服务未返回模型列表 → 请到控制台「开通管理」页查看模型ID")
    except urllib.error.HTTPError as e:
        warn(f"查询模型列表失败（HTTP {e.code}）→ 请到控制台「开通管理」页查看/开通模型ID")
    except Exception as e:  # noqa: BLE001
        warn(f"查询模型列表失败：{e} → 请到控制台「开通管理」页查看模型ID")

def cmd_check(args, cfg):
    prov = llm_provider(cfg)
    mode = {"ark": "全自动（Ark）", "zhipu": "半自动（智谱文字）"}.get(prov, "手动模式（未填Key）")
    print(f"\n== 绘本流水线 · 环境自检 ==\n模式：{mode}")
    for r in (cfg.get("refs") or []):
        p = ROOT / r
        print(f"  {'✓' if p.exists() else '✗'} 参考图 {p.name}" + ("" if p.exists() else "  ←文件缺失"))
    for fname in FONT_REGISTRY:
        p = find_font(fname)
        bold = FONT_REGISTRY[fname][1].get("粗")
        has_b = "，含粗体" if bold and find_font(fname + "粗") else ""
        print(f"  {'✓' if p else '◁'} 字体 {fname}"
              + (f"（{p.name}{has_b}）" if p else "（未下载，下载地址见 fonts/README.md；用到时会自动用别的字体顶替）"))
    print("  ▸ 看每款字体的实际效果：python3 pipeline.py fonts")
    if not prov:
        print("  ◁ 未填 API Key：文字/生图走手动模式（零成本，功能不受影响）")
        print("  ▸ 填好 Key 后再跑一次：python3 pipeline.py check")
        return
    ok = True
    tmodel = (cfg.get("text_model") or "").strip() if prov == "ark" else "glm-4.7-flash"
    print(f"\n[1/2] 文字模型 ping → {tmodel}")
    out = llm_chat(cfg, "你是测试助手。", "只回复两个字母：OK", timeout=60)
    if out:
        print(f"  ✓ 文字模型可用（返回：{str(out).strip()[:30]}）")
    else:
        ok = False
        print("  ✗ 文字模型不可用，诊断见上方")
        if prov == "ark":
            ark_list_models(cfg)
    if prov == "ark":
        imodel = (cfg.get("image_model") or "").strip()
        print(f"\n[2/2] 生图模型 ping → {imodel}（费用约 {cfg.get('image_price', 0.12)} 元）")
        if confirm("调用一次最小生图测试？"):
            raw, err = ark_image_once(cfg, "一只红苹果，居中，纯白背景，极简儿童插画风格", timeout=120, size="1024x1024")
            if raw:
                print(f"  ✓ 生图模型可用（返回 {len(raw) // 1024}KB 图片数据）")
            else:
                ok = False
                print(f"  ✗ 生图失败：{err}")
                print("  排查：①控制台「开通管理」确认已开通该生图模型 ②模型ID换成控制台显示值 ③Key/额度")
        else:
            print("  ◁ 已跳过（不影响文字链路验证）")
    else:
        print("\n[2/2] 生图：当前 Key 不负责生图（生图走即梦手动模式），跳过")
    print(f"\n== 自检结束：{'全部通过 ✓' if ok else '存在待修复项 ✗（按上方诊断处理后重跑 check）'} ==")

# ---------------------------------------------------------------- 命令：styles

def cmd_styles(args, cfg):
    cats = [("styles 风格", "styles"), ("palettes 色系", "palettes"),
            ("themes 主题", "themes"), ("structures 结构", "structures")]
    for title, kind in cats:
        print(f"\n== {title} ==")
        for n in preset_names(kind):
            d = preset_load(kind, n)
            extra = ""
            if kind == "styles":
                extra = f"｜推荐色系：{d.get('recommended_palette')}｜字体：{'/'.join(d['fonts'].values())}"
            elif kind == "structures":
                extra = f"｜{d['pages']}页（{d['story_pages']}页故事）"
            print(f"  {n} —— {d.get('desc','')}{extra}")

# ---------------------------------------------------------------- 命令：new

def cmd_new(args, cfg):
    nb = cfg.get("next_book", {}) or {}
    # 四层参数：CLI > config预填 > 菜单 > 推荐默认
    style = args.style or nb.get("style") or None
    if not style:
        names = preset_names("styles")
        style = names[arrow_menu("选择画面风格", [f"{n} —— {preset_load('styles', n)['desc']}" for n in names])]
    style_d = preset_load("styles", style, where="config.yaml 的 next_book.style（或 new 命令的 --style）")

    palette = args.palette or nb.get("palette") or None
    if not palette:
        names = preset_names("palettes")
        rec = style_d.get("recommended_palette")
        dflt = names.index(rec) if rec in names else 0
        palette = names[arrow_menu("选择色系", [f"{n} —— {preset_load('palettes', n)['desc']}" for n in names], dflt)]

    theme = args.theme or nb.get("theme") or None
    if not theme:
        names = preset_names("themes")
        theme = names[arrow_menu("选择故事主题", [f"{n} —— {preset_load('themes', n)['desc']}" for n in names])]

    structure = args.structure or nb.get("structure") or None
    if not structure:
        names = preset_names("structures")
        structure = names[arrow_menu("选择绘本结构", [f"{n} —— {preset_load('structures', n)['desc']}" for n in names])]
    st_d = preset_load("structures", structure, where="config.yaml 的 next_book.structure（或 new 命令的 --structure）")

    name = args.name or nb.get("name") or ""
    if not name:
        name = input("给这本书起个名字（例：勇气种子）: ").strip()
    if not name:
        die("书名不能为空")
    if book_dir(name).exists():
        die(f"books/{name} 已存在，换个书名或删除旧目录")

    idea = args.idea or nb.get("idea") or ""
    theme_d = preset_load("themes", theme, where="config.yaml 的 next_book.theme（或 new 命令的 --theme）")

    book = dict(name=name, style=style, palette=palette, theme=theme, structure=structure,
                pages=st_d["pages"], story_pages=st_d["story_pages"],
                cover_title="", cover_subtitle="", cost_confirmed=False,
                layout_seed=random.randint(1, 99999),
                idea=idea, created=datetime.now().strftime("%Y-%m-%d %H:%M"))
    d = book_dir(name)
    (d / "prompts").mkdir(parents=True)
    (d / "images").mkdir()
    (d / "manual_prompts").mkdir()
    (d / "props").mkdir()
    book_save(name, book)

    print(f"\n✓ 已创建《{name}》：风格={style}｜色系={palette}｜主题={theme}｜结构={structure}（{book['pages']}页）")
    info(f"这本书的设置和逐项填写说明 → books/{name}/book.yaml（每项可选值都列在行尾）")

    chars_txt = "；".join(f"{k}：{v}" for k, v in (cfg.get("characters") or {}).items())
    k = theme_d.get("kind", "story")
    if k == "cognitive":
        o_prompt = cognitive_outline_prompt(book, theme_d, idea)
    elif k == "game":
        o_prompt = game_outline_prompt(book, theme_d, idea)
    else:
        o_prompt = outline_prompt(book, theme_d, chars_txt, idea)

    out = llm_chat(cfg, "你是温暖治愈系儿童绘本作者，语言简洁不说教。", o_prompt) if llm_provider(cfg) else None
    if out:
        (d / "outline.md").write_text(out, encoding="utf-8")
        info(f"大纲已写入 books/{name}/outline.md（可直接手改后继续）")
    else:
        (d / "manual_prompts" / "01_大纲提示词.txt").write_text(o_prompt, encoding="utf-8")
        if llm_provider(cfg):
            warn("API 调用失败，已自动降级为手动模式（跑 python3 pipeline.py check 可定位问题）")
        print(f"""
▸ 手动模式：
  1. 打开 books/{name}/manual_prompts/01_大纲提示词.txt，全文复制
  2. 粘贴到 豆包/DeepSeek 网页版发送
  3. 把回答全文粘贴保存到 books/{name}/outline.md
  4. 再执行：python3 pipeline.py storyboard {name}""")

# ---------------------------------------------------------------- 命令：storyboard

def cmd_storyboard(args, cfg):
    name = args.name
    book, d = book_load(name)
    outline_p = d / "outline.md"
    if not outline_p.exists() or not outline_p.read_text(encoding="utf-8").strip():
        die(f"books/{name}/outline.md 不存在或为空。请先完成大纲（new 的手动/自动流程）")
    outline = outline_p.read_text(encoding="utf-8")
    theme = preset_load("themes", book["theme"], where=f"books/{name}/book.yaml 的 theme 一行")
    k = theme.get("kind", "story")
    if k == "cognitive":
        sb_prompt = cognitive_storyboard_prompt(book, theme, outline)
    elif k == "game":
        sb_prompt = game_storyboard_prompt(book, theme, outline)
    else:
        sb_prompt = storyboard_prompt(book, theme, outline)

    out = llm_chat(cfg, "你是儿童绘本分镜师，输出严格遵循要求的Markdown表格。", sb_prompt) if llm_provider(cfg) else None
    if out:
        (d / "storyboard.md").write_text(out, encoding="utf-8")
        info(f"分镜表已写入 books/{name}/storyboard.md（可手改后继续）")
        rows = parse_storyboard(out, book["pages"])
        if rows:
            info(f"解析到 {len(rows)} 页分镜")
        props = parse_props(out)
        if props:
            info(f"识别到 {len(props)} 个关键道具：{'、'.join(n for n, _ in props)}｜它们会在多个页面出现。"
                 f"执行 python3 pipeline.py props {name} 生成道具设定图（每个 1 张图），保证每页长得一样；不需要可以跳过")
    else:
        (d / "manual_prompts" / "02_分镜提示词.txt").write_text(sb_prompt, encoding="utf-8")
        if llm_provider(cfg):
            warn("API 调用失败，已自动降级为手动模式（跑 python3 pipeline.py check 可定位问题）")
        print(f"""
▸ 手动模式：
  1. 打开 books/{name}/manual_prompts/02_分镜提示词.txt，全文复制（大纲已附在里面）
  2. 粘贴到 豆包/DeepSeek 网页版发送
  3. 把回答全文（表格 + 后面的「关键道具」清单）粘贴保存到 books/{name}/storyboard.md
  4.（可选）python3 pipeline.py props {name}  给反复出现的物品生成设定图
  5. 再执行：python3 pipeline.py prompts {name}""")

# ---------------------------------------------------------------- 命令：prompts

def cmd_prompts(args, cfg):
    name = args.name
    book, d = book_load(name)
    sb_p = d / "storyboard.md"
    if not sb_p.exists() or not sb_p.read_text(encoding="utf-8").strip():
        die(f"books/{name}/storyboard.md 不存在或为空。先完成 storyboard 步骤")
    sb_text = sb_p.read_text(encoding="utf-8")
    rows = parse_storyboard(sb_text, book["pages"])
    if not rows:
        die("分镜表解析失败。storyboard.md 需为「页码|场景|人物动作与表情|本页情绪|配文」Markdown表格")
    style = preset_load("styles", book["style"], where=f"books/{name}/book.yaml 的 style 一行")
    palette = preset_load("palettes", book["palette"], where=f"books/{name}/book.yaml 的 palette 一行")
    theme = preset_load("themes", book["theme"], where=f"books/{name}/book.yaml 的 theme 一行")
    outline_head = (d / "outline.md").read_text(encoding="utf-8") if (d / "outline.md").exists() else ""

    # 故事类主题带完整角色块；认知/游戏类默认无角色，但若书名想法或大纲提到配置里的角色，则作为互动配角出场
    chars_block = ""
    if theme.get("kind", "story") == "story":
        if want_char_refs(style, (book.get("idea") or "") + outline_head, cfg):     # 与 images 命令的判断一致
            refs = [ROOT / r for r in (cfg.get("refs") or [])]
            refs_txt = "、".join(r.name for r in refs if r.exists())
            chars = "；".join(f"{k}：{v}" for k, v in (cfg.get("characters") or {}).items())
            chars_block = (f"【角色参考】\n参考图只用来确定角色的长相、发型和服装，保持这些一致；"
                           f"**不要沿用参考图的画法**，画面必须按上面【画风】【配色要求】重新绘制。\n【角色一致性】\n{chars}")
        else:
            chars = "；".join(f"{k}：{v}" for k, v in (cfg.get("characters") or {}).items())
            chars_block = f"【角色一致性】\n{chars}（按当前画风呈现）"
    else:
        blob = (book.get("idea") or "") + outline_head
        for cname, cdesc in (cfg.get("characters") or {}).items():
            if cname in blob:
                role = "认知" if theme.get("kind") == "cognitive" else "猜谜"
                refs_txt = "、".join((ROOT / r).name for r in (cfg.get("refs") or []) if (ROOT / r).exists())
                chars_block = (f"【角色参考】\n参考图只用来确定角色的长相、发型和服装，保持这些一致；"
                               f"**不要沿用参考图的画法**，画面必须按上面【画风】【配色要求】重新绘制。\n"
                               f"【角色一致性】\n{cname}：{cdesc}（作为{role}互动配角出现，体积小于认知对象）")
                break

    n = book["pages"]
    # 道具一致性：分镜表「关键道具」清单 + books/书名/props/ 里的道具设定图；哪一页提到了道具，就给哪一页加上
    props = book_props(d, sb_text)
    char_img = ("【角色参考】" in chars_block
                and any((ROOT / r).exists() for r in (cfg.get("refs") or [])))
    pages_with_props = []
    for i, row in enumerate(rows[:n]):
        kind = "cover" if i == 0 else ("back" if i == n - 1 else "story")
        names = props_on_page(props, " ".join(str(row.get(k, "")) for k in ("scene", "action", "mood", "caption_plain", "caption")))
        if names:
            pages_with_props.append(i + 1)
        txt = build_page_prompt(row, style, palette, chars_block, cfg, kind, theme=theme,
                                props_block=prop_block(d, props, names, char_img))
        (d / "prompts" / f"page{i+1:02d}.md").write_text(txt, encoding="utf-8")
    info(f"已生成 {min(len(rows), n)} 个逐页提示词 → books/{name}/prompts/pageNN.md")
    if props:
        n_sheet = sum(1 for nm in props if prop_file(d, nm))
        info(f"关键道具 {len(props)} 个（已有设定图 {n_sheet} 个）：{'、'.join(props)}｜出现在第 "
             f"{','.join(map(str, pages_with_props)) or '—'} 页"
             + ("" if n_sheet == len(props) else f"\n  ▸ 还没有设定图的道具只靠文字描述保持一致；想更稳：python3 pipeline.py props {name}"))

    # 即梦粘贴清单
    refs_note = ""
    if style.get("needs_refs") or chars_block:
        refs_note = "先上传参考图：" + "、".join(str(ROOT / r) for r in (cfg.get("refs") or [])) + "（保角色一致）\n"
    lines = [f"# 即梦手动出图粘贴清单 —— 《{name}》\n",
             "> 流程：即梦 → 图片生成 → 参考图生图 → 按下面顺序操作 → 生成后图片另存为对应文件名，放进 books/%s/images/\n" % name]
    if refs_note:
        lines.append(f"> {refs_note}")
    if props:
        lines.append("> 涉及关键道具的页面，还要把对应的道具设定图（books/%s/props/）一起上传，顺序见该页提示词末尾的「参考图顺序」\n" % name)
    for i in range(n):
        p = d / "prompts" / f"page{i+1:02d}.md"
        if not p.exists():
            continue
        tag = {0: "封面", n - 1: "封底"}.get(i, "故事页")
        body = p.read_text(encoding="utf-8")
        ups = [_rel(prop_file(d, nm)) for nm in props_on_page(props, body) if prop_file(d, nm)]
        lines.append(f"\n---\n\n## page{i+1:02d}（{tag}）→ 保存为 images/page{i+1:02d}.png\n\n"
                     + (f"↑ 本页额外上传的道具设定图：{'、'.join(ups)}\n\n" if ups else "") + body)
    (d / "prompts" / "即梦粘贴清单.md").write_text("\n".join(lines), encoding="utf-8")
    info("已生成粘贴清单 → prompts/即梦粘贴清单.md")

    # 封面标题候选 + 小红书发布文案（共用的故事素材）
    sample_caps = "\n".join(f"第{r['page']}页：{r.get('caption_plain', r.get('caption', ''))}" for r in rows[:5] if r.get("caption"))
    if llm_provider(cfg):
        print("正在生成封面标题候选…")
        titles = llm_chat(cfg, "你是小红书爆款笔记标题专家。", cover_title_prompt(book, theme, outline_head))
        if not titles:
            warn("API 调用失败，封面标题候选已降级为公式模板")
    else:
        titles = None
    cand = [f"# 封面标题候选 —— 《{name}》\n"]
    if titles:
        cand.append("从下面选一个，填进 books/%s/book.yaml 的 cover_title（副标题填 cover_subtitle）\n" % name)
        cand.append(titles)
    else:
        formulas = "\n".join(f"  · {f}" for f in theme.get("cover_formulas", []))
        cand.append("手动模式：参考下面的爆款标题公式，自拟一个主标题（≤20字）和一句副标题，\n填进 books/%s/book.yaml 的 cover_title / cover_subtitle\n" % name)
        cand.append("爆款标题公式：\n" + formulas)
        if outline_head:
            cand.append("\n故事简介参考（取自大纲开头）：\n" + outline_head[:300])
    (d / "prompts" / "封面标题候选.md").write_text("\n".join(cand), encoding="utf-8")
    info("封面标题候选 → prompts/封面标题候选.md")

    # 小红书发布文案（3个完整方案，任选直接复制）
    note = llm_chat(cfg, "你是小红书爆款亲子绘本笔记文案专家。", note_copy_prompt(book, theme, outline_head, sample_caps)) if llm_provider(cfg) else None
    if note:
        (d / "发布文案.md").write_text(note, encoding="utf-8")
    else:
        if llm_provider(cfg):
            warn("API 调用失败，发布文案已降级为素材拼装方案")
        # 手动模式：用书里真实素材自动拼装3个完整方案（无填空）
        (d / "manual_prompts" / "03_发布文案提示词.txt").write_text(
            note_copy_prompt(book, theme, outline_head, sample_caps), encoding="utf-8")
        variants = compose_note_variants(book, theme, outline_head, rows)
        parts = [f"# 小红书发布文案 —— 《{name}》（3个方案，任选一个整段复制即可）\n"]
        for i, (ang, t, body, tags) in enumerate(variants, 1):
            parts.append(f"\n---\n\n## ✂️ 方案{'一二三'[i-1]} · {ang}\n\n**标题**：{t}\n\n**正文**：\n\n{body}\n\n**标签**：\n{tags}")
        parts.append("\n---\n\n> 想要更贴合你口味的版本：打开 manual_prompts/03_发布文案提示词.txt 复制到豆包，把回答替换本文件即可。")
        (d / "发布文案.md").write_text("\n".join(parts), encoding="utf-8")
    info("小红书发布文案（3方案） → books/%s/发布文案.md（发布时直接复制，可手改）" % name)
    print(f"""
▸ 下一步：
  自动模式（已填ark Key）：python3 pipeline.py images {name}
  手动模式：打开 prompts/即梦粘贴清单.md 逐页出图存入 images/，
            并把选定的标题填进 book.yaml 的 cover_title，
            发布文案（books/{name}/发布文案.md）可先手改，然后：
            python3 pipeline.py assemble {name}""")

# ---------------------------------------------------------------- 命令：images

def cmd_images(args, cfg, yes=False):
    name = args.name
    book, d = book_load(name)
    style = preset_load("styles", book["style"], where=f"books/{name}/book.yaml 的 style 一行")
    img_dir = d / "images"
    n = book["pages"]
    only = set()
    if args.only:
        only = {int(x) for x in args.only.split(",") if x.strip().isdigit()}

    def missing():
        return [i for i in range(1, n + 1) if not (img_dir / f"page{i:02d}.png").exists()]

    if args.mock:  # 占位图（测试汇出用，零费用）
        palette = preset_load("palettes", book["palette"], where=f"books/{name}/book.yaml 的 palette 一行")
        for i in missing():
            if only and i not in only:
                continue
            c = hex_rgb(palette["colors"]["bg"])
            im = Image.new("RGB", tuple(int(x) for x in (cfg.get("image_size") or "1536x2048").split("x")), c)
            dr = ImageDraw.Draw(im)
            pc = hex_rgb(palette["colors"]["primary"])
            dr.rectangle([0, int(im.height * 0.8), im.width, im.height], fill=pc)  # 模拟文字预留区
            dr.text((im.width // 2 - 60, im.height // 2 - 30), f"P{i:02d}", fill=pc)
            im.save(img_dir / f"page{i:02d}.png")
        info(f"已生成占位图（灰色模拟页）→ books/{name}/images/")
        return

    if not llm_provider(cfg) or not (cfg.get("api", {}).get("ark") or "").strip():
        m = missing()
        print(f"""
▸ 手动模式：还缺 {len(m)}/{n} 页图片 {['page%02d.png' % i for i in m][:6]}{'…' if len(m) > 6 else ''}
  出图指引见：books/{name}/prompts/即梦粘贴清单.md
  图片按 page01.png ~ page{n:02d}.png 命名放进 books/{name}/images/
  齐了之后执行：python3 pipeline.py assemble {name}""")
        return

    if args.force:
        # --force 重生成（覆盖旧图）：有 --only 时只重做指定页，否则全部重做
        todo = sorted(only) if only else list(range(1, n + 1))
    else:
        todo = [i for i in missing() if (not only or i in only)]
    if not todo:
        if only:
            info(f"指定的页 {sorted(only)} 已存在，无需生成（要重画请加 --force，会覆盖旧图）")
        else:
            info(f"{n} 页图片已齐全，无需生成（要全部重画请加 --force）")
        return
    price = float(cfg.get("image_price") or 0.12)
    est = len(todo) * price
    if not book.get("cost_confirmed") and not yes:
        if not confirm(f"将调用 Seedream 生成 {len(todo)} 页，预估费用 ≈ {est:.1f} 元（单价{price}元/张，失败重试不另计）。开始？"):
            die("已取消")
    # 角色参考图：风格默认需要，或书里出现了配置中的角色（如认知书里的小布）
    blob = (book.get("idea") or "")
    op = d / "outline.md"
    if op.exists():
        blob += op.read_text(encoding="utf-8")
    want_refs = want_char_refs(style, blob, cfg)
    refs = [r for r in (ROOT / x for x in (cfg.get("refs") or [])) if r.exists()] if want_refs else []
    if refs:
        info(f"角色参考图（base64自动上传）：{', '.join(r.name for r in refs)}")
    # 道具设定图：提示词里提到了哪个道具，就把它的设定图和角色设定图一起上传（顺序与提示词里的「参考图顺序」一致）
    sb_p = d / "storyboard.md"
    props = book_props(d, sb_p.read_text(encoding="utf-8") if sb_p.exists() else "")
    for i in todo:
        p = d / "prompts" / f"page{i:02d}.md"
        if not p.exists():
            warn(f"page{i:02d}.md 提示词不存在，跳过（先执行 prompts）")
            continue
        body = p.read_text(encoding="utf-8")
        prefs = [f for f in (prop_file(d, nm) for nm in props_on_page(props, body)) if f]
        if prefs:
            info(f"page{i:02d} 的道具设定图：{'、'.join(f.name for f in prefs)}")
        print(f"生成 page{i:02d} …", flush=True)
        raw = gen_image(cfg, body, refs + prefs)
        (img_dir / f"page{i:02d}.png").write_bytes(raw)
        info(f"page{i:02d}.png 完成")
    book["cost_confirmed"] = True
    book_save(name, book)
    m = missing()
    info("全部页面完成" if not m else f"还缺 {m}（可用 --only 重试）")
    if not m:
        print(f"▸ 下一步：python3 pipeline.py assemble {name}")

# ---------------------------------------------------------------- 命令：assemble

# ---------------------------------------------------------------- 命令：props（道具设定图）

def prop_sheet_prompt(style, palette, name, desc):
    """道具设定图提示词：白底多角度的同一件物品，按本书的画风画"""
    return "\n\n".join([
        f"【画风】{style['style_prompt']}",
        f"【配色要求】{palette['prompt_fragment']}",
        f"【道具设定图】「{name}」的设定参考图" + (f"：{desc}。" if desc else "。"),
        "画面里只有这一件物品，把同一件物品并排画出三个角度（正面、侧面、背面或45°斜视角），"
        "三个角度的大小、造型、颜色和细节完全相同，完整清晰不被裁切；纯色浅底铺满整个画面直到四边。按上面的画风绘制。",
        "【禁止事项】不要出现人物、手、场景和文字；不要画成几件不同的物品；不要改变物品的颜色和造型。",
        "【画幅规则】背景色必须一直铺到画面四条边（满版），不要白边、不要边框、不要相框/卡片式留边。",
    ])

def cmd_props(args, cfg, yes=False):
    """道具设定图：反复出现的关键道具每个一张设定图；之后出图时自动作为参考图上传，保证每页长得一样"""
    name = args.name
    book, d = book_load(name)
    sb_p = d / "storyboard.md"
    if not sb_p.exists() or not sb_p.read_text(encoding="utf-8").strip():
        die(f"books/{name}/storyboard.md 不存在或为空。先完成 storyboard 步骤")
    props = book_props(d, sb_p.read_text(encoding="utf-8"))
    if not props:
        print(f"\n《{name}》没有需要保持一致的物品，不用做道具设定图。"
              f"\n  想加：打开 books/{name}/storyboard.md，在表格后面写上\n"
              f"    ## 关键道具\n    - 自行车｜红色小自行车，白色车篮\n"
              f"  再执行本命令；也可以直接把一张物品图放进 books/{name}/props/（文件名=道具名，如 自行车.png）")
        return
    print(f"\n《{name}》的关键道具（来自 storyboard.md 末尾的「关键道具」清单，可手改）：")
    for nm, desc in props.items():
        print(f"  {'✓' if prop_file(d, nm) else '◁'} {nm}  {desc}")
    only = {x.strip() for x in (getattr(args, "only", "") or "").split(",") if x.strip()}
    bad = only - set(props)
    if bad:
        die(f"--only 里有不在清单里的道具：{'、'.join(sorted(bad))}。可选：{' / '.join(props)}")
    todo = [nm for nm in props if (not only or nm in only) and (args.force or not prop_file(d, nm))]
    if not todo:
        info("道具设定图已齐全，无需生成（要重画加 --force；只重画一个用 --only 自行车 --force）")
        print(f"▸ 下一步：python3 pipeline.py prompts {name}（把道具设定图接进逐页提示词）")
        return
    style = preset_load("styles", book["style"], where=f"books/{name}/book.yaml 的 style 一行")
    palette = preset_load("palettes", book["palette"], where=f"books/{name}/book.yaml 的 palette 一行")
    (d / "props").mkdir(exist_ok=True)
    if not (cfg.get("api", {}).get("ark") or "").strip():        # 手动模式：出提示词清单
        lines = [f"# 道具设定图 · 即梦手动出图粘贴清单 —— 《{name}》\n",
                 "> 每段提示词各生成一张，另存为 books/%s/props/<道具名>.png，然后执行：python3 pipeline.py prompts {name}\n" % name]
        for nm in todo:
            lines.append(f"\n---\n\n## {nm} → 保存为 props/{nm}.png\n\n" + prop_sheet_prompt(style, palette, nm, props[nm]))
        (d / "prompts" / "道具设定图提示词.md").write_text("\n".join(lines), encoding="utf-8")
        print(f"\n▸ 手动模式：还缺 {len(todo)} 张道具设定图。打开 books/{name}/prompts/道具设定图提示词.md 逐张出图，"
              f"按文件名放进 books/{name}/props/ 后执行：python3 pipeline.py prompts {name}")
        return
    price = float(cfg.get("image_price") or 0.12)
    if not yes and not confirm(f"将为 {len(todo)} 个道具各生成 1 张设定图（{'、'.join(todo)}），"
                               f"预估费用 ≈ {len(todo) * price:.1f} 元。开始？"):
        die("已取消")
    for nm in todo:
        print(f"生成道具设定图「{nm}」…", flush=True)
        (d / "props" / f"{nm}.png").write_bytes(gen_image(cfg, prop_sheet_prompt(style, palette, nm, props[nm])))
        info(f"道具设定图完成 → books/{name}/props/{nm}.png（不满意可自己用图片软件改，或 --only {nm} --force 重画）")
    miss = [nm for nm in props if not prop_file(d, nm)]
    print(f"\n▸ 下一步：python3 pipeline.py prompts {name}（会把道具设定图接进相关页面的提示词）→ images"
          + (f"\n  还有 {len(miss)} 个道具没有设定图：{'、'.join(miss)}（这些只靠文字描述保持一致）" if miss else ""))

# ---------------------------------------------------------------- 智能排版（满版裁边 + 避让物体 + 重点词放大）

LINE_H = 1.3                                    # 行高 = 字号 × 1.3
GW, GH = 48, 64                                 # 物体密度网格
_NO_START = set("，。！？、；：）」』”’…—·,!?;:)")
_BREAK_AFTER = set("，。！？、；：,!?;:…")        # 这些标点之后可以分行
_MODIFIERS = set("红黄蓝绿紫白黑灰青橙粉金棕大大小甜酸香圆弯长短胖瘦新嫩亮深浅")
_ATOM_RE = re.compile(r"[0-9A-Za-z]+(?:[-'.][0-9A-Za-z]+)*|.", re.S)
_ANCHORS = {"tl": (0, 0, "left"), "tc": (0.5, 0, "center"), "tr": (1, 0, "right"),
            "ml": (0, 0.5, "left"), "mr": (1, 0.5, "right"),
            "bl": (0, 1, "left"), "bc": (0.5, 1, "center"), "br": (1, 1, "right")}
ANCHOR_CN = {"tl": "左上", "tc": "顶部居中", "tr": "右上", "ml": "左侧居中", "mr": "右侧居中",
             "bl": "左下", "bc": "底部居中", "br": "右下"}

def _maxdiff(s, color):
    d = ImageChops.difference(s, Image.new("RGB", s.size, color))
    r, g, b = d.split()
    return ImageChops.lighter(ImageChops.lighter(r, g), b)

def autocrop_border(img, T=8):
    """检测并裁掉四周的纯色边框，再恢复成原尺寸的 3:4 满版图；没有边框返回 None"""
    W, H = img.size
    s = img.resize((max(1, W // 4), max(1, H // 4)), Image.BOX)
    w, h = s.size
    bw = max(2, w // 50)
    sp = s.load()
    ring = [(x, y) for y in range(h) for x in range(w)
            if x < bw or x >= w - bw or y < bw or y >= h - bw]
    med = []
    for k in range(3):
        vals = sorted(sp[x, y][k] for x, y in ring)
        med.append(vals[len(vals) // 2])
    dp = _maxdiff(s, tuple(med)).load()
    ring_dev = sorted(dp[x, y] for x, y in ring)
    if ring_dev[int(len(ring_dev) * 0.9)] > 6:          # 外圈本身不是纯色 → 满版图
        return None

    def frow(y):
        return sum(1 for x in range(w) if dp[x, y] > T) / w

    def fcol(x):
        return sum(1 for y in range(h) if dp[x, y] > T) / h

    top = next((y for y in range(h) if frow(y) > 0.6), 0)
    bot = next((y for y in range(h - 1, -1, -1) if frow(y) > 0.6), h - 1)
    left = next((x for x in range(w) if fcol(x) > 0.6), 0)
    right = next((x for x in range(w - 1, -1, -1) if fcol(x) > 0.6), w - 1)
    m = (left / w, top / h, (w - 1 - right) / w, (h - 1 - bot) / h)
    if max(m) > 0.12 or min(m) < 0.006:                 # 边框太宽（多半不是边框）或没有边框
        return None
    # 边框靠外的一半必须干净（排除渐变背景被误判成边框）
    outer = sorted(dp[x, y] for y in range(h) for x in range(w)
                   if x < left // 2 or x > right + (w - right) // 2
                   or y < top // 2 or y > bot + (h - bot) // 2)
    if outer[int(len(outer) * 0.95)] > T + 4:
        return None
    inset = int(min(W, H) * 0.012)
    l, t = left * 4 + inset, top * 4 + inset
    r, b = (right + 1) * 4 - inset, (bot + 1) * 4 - inset
    pw, ph = r - l, b - t
    ar = W / H
    if pw / ph > ar:                                   # 面板偏宽 → 收宽度
        nw = int(ph * ar); c = (l + r) // 2; l, r = c - nw // 2, c - nw // 2 + nw
    else:                                              # 面板偏高 → 收高度
        nh = int(pw / ar); c = (t + b) // 2; t, b = c - nh // 2, c - nh // 2 + nh
    return img.crop((l, t, r, b)).resize((W, H), Image.LANCZOS)

def busy_grid(img):
    """GW×GH 网格的「物体密度」0~1：偏离背景色的区域（先膨胀，让果柄等细线也算）模糊后求均值，0=空白"""
    W, H = img.size
    s = img.resize((max(1, W // 4), max(1, H // 4)), Image.BOX)
    raw = s.tobytes()
    cnt, acc = collections.Counter(), {}
    for i in range(0, len(raw), 3):
        k = (raw[i] >> 4, raw[i + 1] >> 4, raw[i + 2] >> 4)
        cnt[k] += 1
        a = acc.get(k)
        if a is None:
            acc[k] = [raw[i], raw[i + 1], raw[i + 2], 1]
        else:
            a[0] += raw[i]; a[1] += raw[i + 1]; a[2] += raw[i + 2]; a[3] += 1
    a = acc[cnt.most_common(1)[0][0]]
    bg = (a[0] // a[3], a[1] // a[3], a[2] // a[3])
    mask = (_maxdiff(s, bg).point(lambda v: 255 if v > 24 else 0)
            .filter(ImageFilter.MaxFilter(7))
            .filter(ImageFilter.BoxBlur(5)))
    dens = mask.resize((GW, GH), Image.BOX)
    return [v / 255 for v in dens.tobytes()]

def caption_atoms(caption, key="", emphasize_english=False):
    """配文 → [(文本, 类型)] 原子；类型 em=重点词 / norm=普通。
    重点词来源：①配文里用【】标出的 ②认知类按「认知对象」自动标（对象全名 + 去掉修饰词后的核心名词，每次出现都标）"""
    text = (caption or "").strip()
    if not text:
        return []
    spans = []
    if "【" in text and "】" in text:
        plain, pos = [], 0                     # 边去括号边记位置：括号去掉后后面的字会前移，不能沿用原下标
        for m in re.finditer(r"【([^【】]*)】", text):
            plain += [text[pos:m.start()], m.group(1)]
            a = sum(map(len, plain)) - len(m.group(1))
            spans.append((a, a + len(m.group(1))))
            pos = m.end()
        plain.append(text[pos:])
        text = "".join(plain)
    elif key and 2 <= len(key.strip()) <= 5:
        k = key.strip()
        core = k
        while len(core) > 2 and core[0] in _MODIFIERS:
            core = core[1:]        # 剥修饰字时至少留2个字：黄香蕉→香蕉；香蕉/白菜这类词首字不是修饰词
        for kw in dict.fromkeys([k, core]):
            start = 0
            while True:
                a = text.find(kw, start)
                if a < 0:
                    break
                spans.append((a, a + len(kw)))
                start = a + 1
    if emphasize_english:
        spans += [(m.start(), m.end()) for m in re.finditer(r"[A-Za-z]+", text)]
    merged = []
    for a, b in sorted(spans, key=lambda s: (s[0], -s[1])):
        if merged and a < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    atoms, pos = [], 0
    for a, b in merged:
        atoms += [(x, "norm") for x in _ATOM_RE.findall(text[pos:a])]
        seg = text[a:b]
        atoms += [(seg, "em")] if len(seg) <= 6 else [(c, "em") for c in seg]
        pos = b
    atoms += [(x, "norm") for x in _ATOM_RE.findall(text[pos:])]
    return atoms

def _layout_lines(dr, atoms, font_of, max_w):
    """原子 → 行。规则：只在标点后断行（不在词组中间断）；单句本身就超宽时才逐字折行；
    重点词整体不拆；标点不在行首；'\\n' 强制换行"""
    ws = [0.0 if a[0] == "\n" else dr.textlength(a[0], font=font_of(a[1])) for a in atoms]
    chunks, cur = [], []                 # 按「标点之后 / 强制换行处」把原子切成词组
    for a, w in zip(atoms, ws):
        if a[0] == "\n":
            if cur:                        # 强制换行前，先把攒着的词组收进去（否则会丢字）
                chunks.append(cur)
            chunks.append([a[0:2] + (w,)]); cur = []
            continue
        cur.append((a[0], a[1], w))
        if a[0] in _BREAK_AFTER:
            chunks.append(cur); cur = []
    if cur:
        chunks.append(cur)
    lines, widths = [[]], [0.0]

    def new_line():
        lines.append([]); widths.append(0.0)

    for ch in chunks:
        if ch[0][0] == "\n":
            new_line()
            continue
        cw = sum(a[2] for a in ch)
        if lines[-1] and widths[-1] + cw > max_w and cw <= max_w:
            new_line()                   # 整组放不下 → 从组前断行
        for text, kind, w in ch:
            if text == " " and not lines[-1]:
                continue
            if lines[-1] and widths[-1] + w > max_w and text not in _NO_START:
                new_line()               # 单组就超宽 → 逐字折行（兜底）
                if text == " ":
                    continue
            lines[-1].append((text, kind, w)); widths[-1] += w
    heights = []
    for ln in lines:
        sizes = [font_of(k).size for _, k, _ in ln]
        heights.append((max(sizes) if sizes else font_of("gap").size) * LINE_H)
    return lines, widths, heights

def line_variants(atoms):
    """生成行式方案：整句一行 / 在标点处分行。返回 [(是否分行, atoms)]，一行优先，其次分行少的"""
    idx = [i for i, a in enumerate(atoms)
           if a[0] in _BREAK_AFTER and not (i + 1 < len(atoms) and atoms[i + 1][0] == "\n")]
    out = []
    for mask in range(1 << min(len(idx), 4)):
        breaks = {idx[j] for j in range(min(len(idx), 4)) if mask >> j & 1}
        new = []
        for i, a in enumerate(atoms):
            new.append(a)
            if i in breaks:
                new.append(("\n", "gap"))
        out.append((bool(breaks), new))
    out.sort(key=lambda v: v[0])
    return out

def _line_x(x0, block_w, line_w, align):
    if align == "left":
        return x0
    if align == "right":
        return x0 + block_w - line_w
    return x0 + (block_w - line_w) / 2

def _draw_lines(im, lines, widths, heights, x0, y0, block_w, align, font_of, fill, stroke_rgb):
    """把文字块直接画在画面上（每个字带一圈浅色细描边，保证任何底色上都看得清）"""
    dr = ImageDraw.Draw(im)
    big = im.width * 0.06                      # 超过这个字号算「标题级」，描边比例收细
    y = y0
    for ln, lw, lh in zip(lines, widths, heights):
        if not ln:                             # 空行 = 段落间隔
            y += lh
            continue
        x = _line_x(x0, block_w, lw, align)
        asc = max(font_of(k).getmetrics()[0] for _, k, _ in ln)
        desc = max(font_of(k).getmetrics()[1] for _, k, _ in ln)
        baseline = y + asc + max(0.0, (lh - asc - desc) / 2)
        for text, kind, w in ln:
            f = font_of(kind)
            ratio = 0.05 if f.size > big else (0.08 if kind != "em" else 0.06)
            dr.text((x, baseline), text, font=f, anchor="ls", fill=fill[kind],
                    stroke_width=max(2, int(f.size * ratio)), stroke_fill=stroke_rgb)
            x += w
        y += lh

def _score(grid, rect, W, H, margin):
    """文字块（可外扩安全带）覆盖到的物体密度均值 ≈ 被压住的面积比例"""
    x0, y0, x1, y1 = rect
    ex0, ey0, ex1, ey1 = x0 - margin, y0 - margin, x1 + margin, y1 + margin
    cw, ch = W / GW, H / GH
    gx0, gx1 = max(0, int(ex0 // cw)), min(GW - 1, int(ex1 // cw))
    gy0, gy1 = max(0, int(ey0 // ch)), min(GH - 1, int(ex1 // ch))
    tot = area = 0.0
    for gy in range(gy0, gy1 + 1):
        oy = min((gy + 1) * ch, ey1) - max(gy * ch, ey0)
        if oy <= 0:
            continue
        row = gy * GW
        for gx in range(gx0, gx1 + 1):
            ox = min((gx + 1) * cw, ex1) - max(gx * cw, ex0)
            if ox <= 0:
                continue
            a = ox * oy
            tot += grid[row + gx] * a
            area += a
    return tot / area if area else 1.0

def _eval_pos(grid, x0, y0, bw, bh, W, H):
    """返回 (压住比例, 综合分)。综合分 = 压住比例 + 0.15×安全带内的物体（先不遮挡，再挑宽敞处）"""
    rect = (x0, y0, x0 + bw, y0 + bh)
    main = _score(grid, rect, W, H, 0)
    return main, main + 0.15 * _score(grid, rect, W, H, W * 0.025)

def _refine(grid, x0, y0, bw, bh, W, H):
    """选好位置后小步挪动文字块，尽量让开物体"""
    step, lo = W * 0.012, W * 0.028
    best = _eval_pos(grid, x0, y0, bw, bh, W, H)[1]
    for _ in range(10):
        improved = False
        for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0), (-1, -1), (1, -1), (-1, 1), (1, 1)):
            nx, ny = x0 + dx * step, y0 + dy * step
            if nx < lo or ny < lo or nx + bw > W - lo or ny + bh > H - lo:
                continue
            sc = _eval_pos(grid, nx, ny, bw, bh, W, H)[1]
            if sc < best - 0.004:
                x0, y0, best = nx, ny, sc
                improved = True
        if not improved:
            break
    return x0, y0

def choose_layout(dr, variants, prefer_wrap, font_of, pad_x, pad_y, grid, W, H, prefer, allowed=None):
    """在「行式 × 位置」的所有组合里选最合适的。返回
    (遮挡等级, 行数, 位置名, x, y, 对齐, lines, widths, heights)；等级 0=不遮挡 1=轻微 2=有遮挡。
    同一等级内：本书偏好的行式 → 行数少 → 偏好的位置；有遮挡时先选遮得最少的"""
    pad = W * 0.045
    cands = []
    for want_wrap, v_atoms in variants:
        lines, widths, heights = _layout_lines(dr, v_atoms, font_of, W * 0.90)
        bw, bh = max(widths) + 2 * pad_x, sum(heights) + 2 * pad_y
        if bw > W - 1.2 * pad or bh > H - 2 * pad:
            continue
        n_lines = sum(1 for ln in lines if ln)
        expect = sum(1 for grp in "".join(a[0] for a in v_atoms).split("\n") if grp.strip())
        vrank = 0 if (want_wrap or n_lines > expect) == prefer_wrap else 1
        for name in (allowed or _ANCHORS):
            fx, fy, align = _ANCHORS[name]
            x0 = pad + fx * (W - 2 * pad - bw)
            y0 = pad + fy * (H - 2 * pad - bh)
            x0, y0 = _refine(grid, x0, y0, bw, bh, W, H)
            main, total = _eval_pos(grid, x0, y0, bw, bh, W, H)
            level = 0 if main <= 0.04 else (1 if main <= 0.12 else 2)
            prank = prefer.index(name) if name in prefer else 99
            key = (level, total if level == 2 else 0.0, vrank, n_lines, prank, total)
            cands.append((key, (level, n_lines, name, x0, y0, align, lines, widths, heights)))
    return min(cands, key=lambda c: c[0])[1] if cands else None

def cmd_assemble(args, cfg):
    name = args.name
    book, d = book_load(name)
    style = preset_load("styles", book["style"], where=f"books/{name}/book.yaml 的 style 一行")
    palette = preset_load("palettes", book["palette"], where=f"books/{name}/book.yaml 的 palette 一行")
    n = book["pages"]
    img_dir = d / "images"
    out_dir = d / "images_with_text"
    out_dir.mkdir(exist_ok=True)

    theme = preset_load("themes", book["theme"], where=f"books/{name}/book.yaml 的 theme 一行")
    rows = []
    sb = d / "storyboard.md"
    if sb.exists():
        rows = parse_storyboard(sb.read_text(encoding="utf-8"), n)
    caps = {r["page"]: r.get("caption", "") for r in rows}
    keys = {r["page"]: r.get("scene", "") for r in rows}   # 认知类：认知对象列，用于自动标重点词
    low_age = theme.get("kind") in ("cognitive", "game")   # 低龄类（认知/游戏）：统一圆润可爱字体

    # 字体：主题可覆盖风格的字体方案；指定字体缺失时自动兜底（标题偏手写感、正文偏清晰），不再静默输出无字版
    font_plan = dict(style["fonts"])
    font_plan.update(theme.get("fonts") or {})

    def _resolve_font(slot, want):
        p = find_font(want)
        if p:
            return p, want
        if low_age:
            order = ["站酷快乐体", "寒蝉全圆体", "站酷庆科黄油体", "小赖字体", "霞鹜文楷", "思源黑体"]
        elif slot == "cover_title":
            order = ["霞鹜文楷", "站酷快乐体", "寒蝉全圆体粗", "思源黑体"]
        else:
            order = ["思源黑体", "霞鹜文楷", "寒蝉全圆体", "站酷快乐体"]
        for alt in order:
            if alt != want and find_font(alt):
                return find_font(alt), alt
        return None, want

    fonts, missing_fonts = {}, []
    for k, v in font_plan.items():
        p, actual = _resolve_font(k, v)
        fonts[k] = p
        if p is None:
            missing_fonts.append(v)
        elif actual != v:
            if v in FONT_REGISTRY:
                why = f"字体「{v}」还没下载（下载地址见 fonts/README.md）"
            elif v.endswith("粗") and v[:-1] in FONT_REGISTRY:
                why = (f"字体「{v[:-1]}」的粗体文件还没下载" if FONT_REGISTRY[v[:-1]][1].get("粗")
                       else f"字体「{v[:-1]}」没有粗体版本（直接填「{v[:-1]}」即可）")
            else:
                why = f"字体名「{v}」不是内置名字（内置可选：{FONT_NAMES}）"
            warn(f"{why}，{k} 已用「{actual}」兜底")
    if missing_fonts:
        warn(f"fonts/ 里没有任何可用字体（{', '.join(sorted(set(missing_fonts)))}）→ 按 fonts/README.md 下载放入 fonts/ 后重跑（本次将只出无字版）")

    colors = {k: hex_rgb(v) for k, v in palette["colors"].items()}
    em_rgb = colors.get("emphasis") or colors["accent"]
    dark, light = colors["title"], colors["bg"]
    body_c = colors.get("body") or dark                 # 内页正文色（色系没给 body 时沿用标题色）

    # ---- 版式：每本书一个随机种子——内页行式/字号/位置偏好整本一致，不同书各不相同
    if getattr(args, "relayout", False) or not book.get("layout_seed"):
        book["layout_seed"] = random.randint(1, 99999)
        book_save(name, book)
    rng = random.Random(int(book["layout_seed"]))
    prefer = list(_ANCHORS)
    rng.shuffle(prefer)
    prefer_wrap = rng.random() < 0.5                 # 本书偏好：整句一行 / 标点处分行
    level = rng.randrange(3)
    title_anchor = rng.choice(["tl", "tc", "tr"])
    # 可选手动指定某页文字位置（book.yaml 的 text_pos: {页码: 位置码}），不填则全自动
    pos_fix = {}
    for k, v in (book.get("text_pos") or {}).items():
        v = str(v).strip().lower()
        try:
            pi = int(k)
        except (TypeError, ValueError):
            continue
        if 1 <= pi <= n and v in _ANCHORS:
            if pi == 1:                                   # 封面标题只放上三分之一，其余位置就近归到顶部
                v = {"ml": "tl", "mr": "tr", "bl": "tl", "bc": "tc", "br": "tr"}.get(v, v)
            pos_fix[pi] = v
    if pos_fix:
        info("手动指定文字位置：" + "，".join(f"p{pi:02d}→{ANCHOR_CN[a]}" for pi, a in sorted(pos_fix.items())) + "（其余页自动）")
    size_fix, one_line_pages = {}, set()
    for k, v in (book.get("text_size") or {}).items():
        try:
            pi = int(k)
        except (TypeError, ValueError):
            continue
        if 2 <= pi <= n:
            size_fix[pi] = v
    for v in (book.get("one_line") or []):
        try:
            pi = int(v)
        except (TypeError, ValueError):
            continue
        if 2 <= pi <= n:
            one_line_pages.add(pi)
    if size_fix:
        info("手动指定字号：" + "，".join(f"p{pi:02d}" for pi in sorted(size_fix)) + "（其余页自动）")
    if one_line_pages:
        info("强制一行展示：" + "，".join(f"p{pi:02d}" for pi in sorted(one_line_pages)) + "（放不下会自动微调字号）")
    em_ratio = 1.5 + 0.12 * rng.randrange(3)
    info(f"版式 #{book['layout_seed']}：行式={'标点处分行' if prefer_wrap else '优先整句一行'}｜封面标题={ANCHOR_CN[title_anchor]}"
         f"｜字号={'小中大'[level]}｜重点词×{em_ratio:.2f}（想换一种排法：python3 pipeline.py assemble {name} --relayout）")

    done = cropped_n = 0
    where_log = []
    for i in range(1, n + 1):
        src = img_dir / f"page{i:02d}.png"
        if not src.exists():
            continue
        im = Image.open(src).convert("RGB")
        W, H = im.size
        cropped = autocrop_border(im)
        if cropped is not None:
            im = cropped
            cropped_n += 1
        grid = busy_grid(im)
        dr = ImageDraw.Draw(im)
        pad = W * 0.045
        s_norm = W * (0.050 + 0.005 * level)                  # 小/中/大 = 图宽的5.0%/5.5%/6.0%，重点词再×1.5~1.74
        k = (i - 2) % 4                                    # 内页在本书的4个首选位置间轮换（哪些位置由本书种子决定）
        page_prefer = prefer[k:] + prefer[:k]

        if i == 1:  # 封面：爆款大标题 + 副标题（位置随本书种子变化）
            title = (book.get("cover_title") or "").strip()
            if not title:
                warn("book.yaml 的 cover_title 还是空的，封面未烙字（标题候选见 prompts/封面标题候选.md）")
            elif not fonts.get("cover_title"):
                warn("封面标题字体不可用，封面未烙字")
            else:
                sub = (book.get("cover_subtitle") or "").strip()
                f_title = load_font(fonts["cover_title"], W * (0.086 + 0.007 * level))
                f_sub = (load_font(fonts["cover_subtitle"], W * 0.036)
                         if sub and fonts.get("cover_subtitle") else None)
                if f_title:
                    fc = {"title": f_title, "sub": f_sub or f_title,
                          "gap": load_font(fonts["cover_title"], W * 0.012)}
                    miss = missing_glyphs(title, f_title)
                    if miss:
                        warn(f"封面标题里有 {len(miss)} 个字「{Path(fonts['cover_title']).stem}」这个字体没有，会显示成方框：{miss}"
                             f"（换一种字体，或改一下标题用字）")
                    atoms = [(a, "title") for a in _ATOM_RE.findall(fit_glyphs(title, f_title))]
                    if sub and f_sub:
                        atoms += [("\n", "gap"), ("\n", "gap")] + [(a, "sub") for a in _ATOM_RE.findall(fit_glyphs(sub, f_sub or f_title))]
                    got = choose_layout(dr, line_variants(atoms), False, lambda k: fc[k],
                                        W * 0.02, W * 0.012, grid, W, H, [pos_fix.get(1, title_anchor)] + prefer,
                                        allowed=(pos_fix[1],) if 1 in pos_fix else ("tl", "tc", "tr"))
                    if got and got[0] == 2 and 1 not in pos_fix:   # 顶部被画面占了 → 全图找空位
                        got = (choose_layout(dr, line_variants(atoms), False, lambda k: fc[k],
                                             W * 0.02, W * 0.012, grid, W, H, [title_anchor] + prefer) or got)
                    if got:
                        lv, _nl, where, x0, y0, align, lines, widths, heights = got
                        _draw_lines(im, lines, widths, heights, x0 + W * 0.02, y0 + W * 0.012, max(widths), align,
                                    lambda k: fc[k], {"title": dark, "sub": colors["subtitle"], "gap": dark}, light)
                        where_log.append(f"封面→{ANCHOR_CN[where]}")
        else:  # 内页/封底：重点词放大 + 自动找空白处（位置不够时允许轻微压到主体）
            cap = caps.get(i, "")
            atoms = caption_atoms(cap, keys.get(i, "") if i != n else "", theme.get("emphasize_english", False))
            brand = (cfg.get("brand") or "").strip()
            if i == n and fonts.get("body"):
                tail = f"{brand} · 完" if brand else "完"
                atoms += [("\n", "gap"), ("\n", "gap")] + [(a, "brand") for a in _ATOM_RE.findall(tail)]
            if atoms and fonts.get("body"):
                s_i = s_norm
                ov = size_fix.get(i)
                if ov is not None:
                    if isinstance(ov, str) and ov.strip() in "小中大" and len(ov.strip()) == 1:
                        s_i = W * (0.050 + 0.005 * "小中大".index(ov.strip()))
                    else:
                        try:
                            s_i = W * float(ov)
                        except (TypeError, ValueError):
                            warn(f"text_size 第{i}页的值「{ov}」看不懂（应填 小/中/大 或数字），已忽略")
                            s_i = s_norm
                f_norm = load_font(fonts["body"], s_i)
                f_em = load_font(fonts["body"], s_i * em_ratio)
                f_brand = load_font(fonts["body"], W * 0.026)
                if f_norm and f_em and f_brand:
                    fc = {"em": f_em, "norm": f_norm, "brand": f_brand,
                          "gap": load_font(fonts["body"], W * 0.010)}
                    atoms = [(fit_glyphs(t, fc[k]) if t != "\n" else t, k) for t, k in atoms]   # 缺的符号自动替换（如 · → •）
                    miss = missing_glyphs("".join(t for t, _ in atoms), f_norm)
                    if miss:
                        warn(f"第{i}页有 {len(miss)} 个字「{Path(fonts['body']).stem}」这个字体没有，会显示成方框：{miss}"
                             f"（换一种字体，或改一下配文用字）")
                    vlist = line_variants(atoms)
                    got = None
                    if i in one_line_pages and vlist:      # 强制整句一行：字号从大到小试到刚好放下
                        fcur, floor = s_i, min(s_norm, W * 0.045)
                        while fcur >= floor:
                            fn = load_font(fonts["body"], fcur)
                            fe = load_font(fonts["body"], fcur * em_ratio)
                            if fn and fe:
                                fc2 = {"em": fe, "norm": fn, "brand": f_brand, "gap": fc["gap"]}
                                g1 = choose_layout(dr, [vlist[0]], prefer_wrap, lambda k: fc2[k],
                                                   fn.size * 0.22, fn.size * 0.14, grid, W, H, page_prefer,
                                                   allowed=(pos_fix[i],) if i in pos_fix else None)
                                if g1 and g1[1] - (1 if i == n else 0) == 1:
                                    got, f_norm, f_em, fc = g1, fn, fe, fc2
                                    break
                            fcur *= 0.95
                        if got is None:
                            warn(f"第{i}页试到最小字号仍放不下一行，已退回自动换行")
                    if got is None:
                        got = choose_layout(dr, vlist, prefer_wrap, lambda k: fc[k],
                                            f_norm.size * 0.22, f_norm.size * 0.14, grid, W, H, page_prefer,
                                            allowed=(pos_fix[i],) if i in pos_fix else None)
                    if got:
                        lv, n_lines, where, x0, y0, align, lines, widths, heights = got
                        _draw_lines(im, lines, widths, heights, x0 + f_norm.size * 0.22, y0 + f_norm.size * 0.14,
                                    max(widths), align, lambda k: fc[k],
                                    {"em": em_rgb, "norm": body_c, "brand": colors["subtitle"], "gap": body_c}, light)
                        cap_lines = n_lines - (1 if i == n else 0)          # 封底扣掉落款行
                        where_log.append(f"p{i:02d}→{ANCHOR_CN[where]}·{cap_lines}行"
                                         + ("（手动）" if i in pos_fix else "")
                                         + ("（轻微贴边）" if lv == 1 else "（有遮挡）" if lv == 2 else ""))
            elif cap:
                warn(f"第{i}页有配文但没有可用字体，未烙字")
        im.save(out_dir / f"page{i:02d}.png")
        done += 1

    if cropped_n:
        info(f"已自动裁掉 {cropped_n} 页四周的白边（原图未动）")
    if where_log:
        info("文字位置：" + "，".join(where_log))

    # PDF
    pages = [out_dir / f"page{i:02d}.png" for i in range(1, n + 1) if (out_dir / f"page{i:02d}.png").exists()]
    if pages:
        first = Image.open(pages[0])
        rest = [Image.open(p) for p in pages[1:]]
        first.save(d / "book.pdf", "PDF", save_all=True, append_images=rest,
                   resolution=150.0)
        info(f"绘本PDF → books/{name}/book.pdf（{len(pages)}页）")

    # 发布素材包：3:4烙字图（小红书直接发布用）+ 发布文案
    pub = d / "发布素材"
    pub.mkdir(exist_ok=True)
    for p in pages:
        shutil.copy2(p, pub / p.name)
    note = d / "发布文案.md"
    if note.exists():
        shutil.copy2(note, pub / "发布文案.md")
        info("发布文案 → 发布素材/发布文案.md")
    else:
        warn("发布文案.md 不存在：执行 python3 pipeline.py prompts 可生成，或手写后放进 books/%s/" % name)
    w, h = Image.open(pages[0]).size
    if abs(w / h - 3 / 4) > 0.02:
        warn(f"当前图片比例 {w}x{h} 不是3:4，发布小红书建议3:4（改 config.yaml 的 image_size 后重出图）")
    info(f"发布素材包 → books/{name}/发布素材/（{len(pages)}张3:4图，可直接发布）")

    info(f"烙字完成 {done}/{n} 页 → books/{name}/images_with_text/（原图未动）")
    if not pages:
        warn("images/ 里还没有图片，先完成 images 步骤")

# ---------------------------------------------------------------- 命令：stylegrid（风格对照图）

STYLE_SAMPLE_SCENE = ("小女孩小布抱着她的泰迪熊豆豆，站在一小片草地上，身旁一朵小黄花；"
                      "全身完整入镜、居中、微笑看着观众。背景简洁干净。")
STYLE_GRID_ORDER = ["治愈水彩", "Q版贴纸", "蜡笔童趣", "复古油画绘本", "韩系简约", "极简认知"]   # 对照图里的排列顺序

def style_sample_prompt(style, palette, chars_block):
    """风格样图提示词：画风 + 色系 + 同一个画面（其余条件全部相同，才看得出画风本身的差别）"""
    return "\n\n".join([
        f"【画风】{style['style_prompt']}",
        f"【配色要求】{palette['prompt_fragment']}",
        chars_block or ("【角色一致性】小女孩小布：棕色蓬松短发，黄色小花发夹，米白色针织开衫，绿色背带裤，红色雨靴；"
                        "泰迪熊豆豆：棕色软绒泰迪熊，黄色围巾"),
        f"【画面】{STYLE_SAMPLE_SCENE}",
        "【构图要求】竖版3:4构图，人物居中、完整入镜，画面上方约四分之一保持简洁。",
        "【禁止事项】\n不要出现任何文字、字母、水印、Logo。\n不要改变人物发型、服装、配色和身体比例。\n"
        "不要出现多余手指、畸形肢体或重复人物。",
        "【画幅规则】背景色必须一直铺到画面四条边（满版），不要白边、不要边框、不要相框/卡片式留边。",
    ])

def _cover(im, w, h):
    """等比缩放后居中裁成 w×h"""
    s = max(w / im.width, h / im.height)
    im2 = im.resize((max(w, round(im.width * s)), max(h, round(im.height * s))), Image.LANCZOS)
    l, t = (im2.width - w) // 2, (im2.height - h) // 2
    return im2.crop((l, t, l + w, t + h))

def _wrap_px(dr, text, font, maxw):
    """按像素宽度逐字折行（对照图里的说明文字用）"""
    lines, cur = [], ""
    for ch in text:
        if not cur or dr.textlength(cur + ch, font=font) <= maxw or ch in _NO_START:
            cur += ch                               # 标点不放在行首
        else:
            lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)
    if len(lines) == 2:                              # 两行时让长短均衡，避免第二行只剩一两个字
        t, best = "".join(lines), None
        for k in range(1, len(t)):
            if t[k] in _NO_START:
                continue
            w1, w2 = dr.textlength(t[:k], font=font), dr.textlength(t[k:], font=font)
            if w1 <= maxw and w2 <= maxw and (best is None or abs(w1 - w2) < best[0]):
                best = (abs(w1 - w2), t[:k], t[k:])
        if best:
            lines = [best[1], best[2]]
    return lines

def compose_style_grid(cells, out):
    """cells: [{style, palette, st, pa, path}] → 3列对照图（6种画风时正好是 3:4）"""
    W, cw, chh, m, gap, top, lab_h, row_gap, bottom = 1536, 480, 640, 30, 18, 188, 250, 30, 50
    rows = (len(cells) + 2) // 3
    sheet = Image.new("RGB", (W, top + rows * (chh + lab_h) + (rows - 1) * row_gap + bottom), (255, 248, 238))
    dr = ImageDraw.Draw(sheet)
    pick = lambda order: next((p for p in (find_font(x) for x in order) if p), None)   # noqa: E731
    f_t = load_font(pick(["站酷快乐体", "霞鹜文楷", "思源黑体"]), 66)
    f_n = load_font(pick(["站酷快乐体", "霞鹜文楷", "思源黑体"]), 36)
    f_d = load_font(pick(["霞鹜文楷", "思源黑体", "站酷快乐体"]), 26)
    f_s = load_font(pick(["霞鹜文楷", "思源黑体", "站酷快乐体"]), 30)
    dark, sub = (107, 74, 78), (138, 155, 126)
    if f_t:
        dr.text((W // 2, 36), f"{len(cells)} 种绘本画风对比", font=f_t, fill=dark, anchor="ma")
    if f_s:
        dr.text((W // 2, 122), "同一个画面（小布抱着豆豆）· 每种画风配它的推荐色系", font=f_s, fill=sub, anchor="ma")
    for i, c in enumerate(cells):
        r, col = divmod(i, 3)
        x, y = m + col * (cw + gap), top + r * (chh + lab_h + row_gap)
        colors = {k: hex_rgb(v) for k, v in c["pa"]["colors"].items()}
        has = c["path"].exists()
        if has:
            im = Image.open(c["path"]).convert("RGB")
            im = _cover(autocrop_border(im) or im, cw, chh)
        else:
            im = Image.new("RGB", (cw, chh), colors["bg"])
        mask = Image.new("L", (cw, chh), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, cw - 1, chh - 1), radius=18, fill=255)
        sheet.paste(im, (x, y), mask)
        dr.rounded_rectangle((x - 2, y - 2, x + cw + 1, y + chh + 1), radius=20, outline=colors["primary"], width=3)
        if not has and f_d:
            dr.text((x + cw // 2, y + chh // 2), "样图尚未生成\n运行 python3 pipeline.py stylegrid",
                    font=f_d, fill=colors["title"], anchor="mm", align="center", spacing=14)
        ly = y + chh + 20
        if f_n:
            cx, cy, r = x + 20, ly + 22, 20
            dr.ellipse((cx - r, cy - r, cx + r, cy + r), fill=colors["primary"])
            dr.text((cx, cy + 1), str(i + 1), font=f_n, fill=colors["bg"], anchor="mm")
            dr.text((x + 52, ly), f"{c['style']} × {c['palette']}", font=f_n, fill=colors["title"])
        ly += 54
        if f_d:
            for ln in _wrap_px(dr, c["st"].get("desc", ""), f_d, cw)[:3]:
                dr.text((x, ly), ln, font=f_d, fill=dark)
                ly += 36
            if c["st"].get("good_for"):
                ly += 4
                for ln in _wrap_px(dr, "适合：" + c["st"]["good_for"].replace(" / ", "·"), f_d, cw)[:2]:
                    dr.text((x, ly), ln, font=f_d, fill=colors["subtitle"])
                    ly += 36
    sheet.save(out)

def cmd_stylegrid(args, cfg, yes=False):
    """风格对照图：每种画风 × 推荐色系，同一个画面各画一张，拼成一张参考图"""
    names = preset_names("styles")
    if not names:
        die("presets/styles/ 里没有任何风格预设")
    out_dir = ROOT / "assets" / "风格样图"
    out_dir.mkdir(parents=True, exist_ok=True)
    order = [n for n in STYLE_GRID_ORDER if n in names] + [n for n in names if n not in STYLE_GRID_ORDER]
    cells = []
    for n in order:
        st = preset_load("styles", n)
        pal = st.get("recommended_palette") or preset_names("palettes")[0]
        pa = preset_load("palettes", pal, where=f"presets/styles/{n}.yaml 的 recommended_palette 一行")
        cells.append(dict(style=n, palette=pal, st=st, pa=pa, path=out_dir / f"{n}_{pal}.png"))
    only = {x.strip() for x in (getattr(args, "only", "") or "").split(",") if x.strip()}
    bad = only - {c["style"] for c in cells}
    if bad:
        die(f"--only 里有不存在的画风：{'、'.join(sorted(bad))}。可选：{' / '.join(order)}")
    todo = ([c for c in cells if c["style"] in only] if only
            else [c for c in cells if args.force or not c["path"].exists()])
    if todo:
        refs = [r for r in (ROOT / x for x in (cfg.get("refs") or [])) if r.exists()]
        refs_txt = "、".join(r.name for r in refs)
        chars = "；".join(f"{k}：{v}" for k, v in (cfg.get("characters") or {}).items())
        chars_block = (f"【角色参考】\n参考图只用来确定角色的长相、发型和服装，保持这些一致；"
                       f"**不要沿用参考图的画法**，画面必须按上面【画风】【配色要求】重新绘制。\n"
                       f"【角色一致性】\n{chars}") if refs and chars else ""
        if not (cfg.get("api", {}).get("ark") or "").strip():       # 手动模式：出提示词清单
            lines = [f"# 风格样图 · 即梦手动出图粘贴清单\n",
                     "> 先上传角色参考图：" + "、".join(str(r) for r in refs) + "\n",
                     "> 每段提示词生成一张图，按下面给的文件名保存到 assets/风格样图/，然后执行：python3 pipeline.py stylegrid\n"]
            for c in todo:
                lines.append(f"\n---\n\n## {c['style']} × {c['palette']} → 保存为 assets/风格样图/{c['path'].name}\n\n"
                             + style_sample_prompt(c["st"], c["pa"], chars_block))
            (out_dir / "即梦粘贴清单.md").write_text("\n".join(lines), encoding="utf-8")
            print(f"\n▸ 手动模式：还缺 {len(todo)} 张风格样图。打开 assets/风格样图/即梦粘贴清单.md 逐张出图，"
                  f"按文件名保存后重新执行：python3 pipeline.py stylegrid")
        else:
            est = len(todo) * float(cfg.get("image_price") or 0.12)
            if not yes and not confirm(f"将调用 Seedream 生成 {len(todo)} 张风格样图，预估费用 ≈ {est:.1f} 元"
                                       f"（单价{cfg.get('image_price', 0.12)}元/张，失败重试不另计）。开始？"):
                die("已取消")
            if refs:
                info(f"角色参考图（base64自动上传）：{refs_txt}")
            for c in todo:
                print(f"生成「{c['style']} × {c['palette']}」…", flush=True)
                c["path"].write_bytes(gen_image(cfg, style_sample_prompt(c["st"], c["pa"], chars_block), refs))
                info(f"样图完成 → {c['path'].relative_to(ROOT)}")
    out = ROOT / "风格对照图.png"
    compose_style_grid(cells, out)
    n_miss = sum(1 for c in cells if not c["path"].exists())
    info(f"风格对照图 → {out.name}" + (f"（还有 {n_miss} 张样图没生成，位置留了空）" if n_miss else ""))

# ---------------------------------------------------------------- 命令：fonts（字体样张）

def cmd_fonts(args, cfg):
    """把 fonts/ 里每款可用字体各写几行真实配文，生成一张样张图，方便挑字体"""
    rows = []
    for fname in FONT_REGISTRY:
        if find_font(fname):
            rows.append((fname, fname))
            if FONT_REGISTRY[fname][1].get("粗") and find_font(fname + "粗"):
                rows.append((fname + "粗", fname + "粗"))
    if not rows:
        die("fonts/ 里没有可用字体，先按 fonts/README.md 下载放入")
    lines = ["红苹果 Apple，大大的苹果红又甜", "香蕉 Banana，弯弯的像月亮船"]
    title = ""
    if getattr(args, "name", ""):
        book, d = book_load(args.name)
        title = (book.get("cover_title") or "").strip()
        sb = d / "storyboard.md"
        if sb.exists():
            caps = [r.get("caption_plain", r.get("caption", "")) for r in parse_storyboard(sb.read_text(encoding="utf-8"), book["pages"])
                    if r.get("caption")]
            lines = caps[1:4] if len(caps) >= 3 else lines
    try:
        lab = ImageFont.truetype("/System/Library/Fonts/PingFang.ttc", 26)
    except Exception:  # noqa: BLE001
        lab = ImageFont.load_default()
    W, size, pad = 1700, 54, 40
    cell = 66 + 92 * len(lines) + (0 if not title else 110)
    sheet = Image.new("RGB", (W, pad + cell * len(rows)), (255, 248, 238))
    dr = ImageDraw.Draw(sheet)
    dark, light = (107, 74, 78), (255, 248, 238)
    y = pad // 2
    for label, fname in rows:
        path = find_font(fname)
        f = load_font(path, size)
        ft = load_font(path, size * 1.25)
        dr.text((pad, y), f"{label}    ←  {path.name}   （预设里就填「{label}」）", font=lab, fill=(138, 155, 126))
        y += 60
        if title:
            dr.text((pad, y), fit_glyphs(title, ft), font=ft, fill=dark, stroke_width=4, stroke_fill=light)
            y += 100
        for ln in lines:
            dr.text((pad, y), fit_glyphs(ln, f), font=f, fill=dark, stroke_width=3, stroke_fill=light)
            y += 92
        y += 24
    out = ROOT / "fonts" / "字体样张.png"
    sheet.save(out)
    info(f"字体样张 → fonts/字体样张.png（{len(rows)} 款）")
    print("  挑好后：在 presets/styles 或 themes 的 fonts 里填对应名字（每项只能填：" + FONT_NAMES + "）")

# ---------------------------------------------------------------- 命令：status

def cmd_status(args, cfg):
    name = args.name
    book, d = book_load(name)
    n = book["pages"]
    prov = llm_provider(cfg)
    mode = "全自动（ark）" if prov == "ark" else ("半自动（智谱文字）" if prov else "手动模式（未填Key）")
    print(f"\n《{name}》｜{book['style']} × {book['palette']}｜{book['theme']}｜{book['structure']}｜模式：{mode}")
    items = [
        ("outline.md 大纲", d / "outline.md"),
        ("storyboard.md 分镜", d / "storyboard.md"),
    ]
    ok = lambda p: p.exists() and p.read_text(encoding="utf-8").strip()
    for label, p in items:
        print(f"  {'✓' if ok(p) else '✗'} {label}")
    np = len(list((d / "prompts").glob("page*.md"))) if (d / "prompts").exists() else 0
    ni = len(list((d / "images").glob("page*.png"))) if (d / "images").exists() else 0
    nt = len(list((d / "images_with_text").glob("page*.png"))) if (d / "images_with_text").exists() else 0
    pdf = (d / "book.pdf").exists()
    print(f"  {'✓' if np >= n else '◁'} 逐页提示词 {np}/{n}")
    props = book_props(d, (d / "storyboard.md").read_text(encoding="utf-8")) if ok(d / "storyboard.md") else {}
    if props:
        ns = sum(1 for nm in props if prop_file(d, nm))
        print(f"  {'✓' if ns == len(props) else '◁'} 道具设定图 {ns}/{len(props)}｜{'、'.join(props)}")
    print(f"  {'✓' if ni >= n else '◁'} 生图 {ni}/{n}" + (f"（缺：{['page%02d' % i for i in range(1, n+1) if not (d/'images'/f'page{i:02d}.png').exists()][:5]}）" if ni < n else ""))
    print(f"  {'✓' if nt >= n else '◁'} 烙字 {nt}/{n}｜PDF {'✓' if pdf else '—'}")
    pubn = len(list((d / "发布素材").glob("page*.png"))) if (d / "发布素材").exists() else 0
    note = (d / "发布文案.md").exists()
    print(f"  {'✓' if note else '◁'} 发布文案｜{'✓' if (pubn and note) else '◁'} 发布素材 {pubn}张")
    if book.get("cover_title"):
        print(f"  ✓ 封面标题：{book['cover_title']}")
    else:
        print("  ◁ 封面标题未定（prompts/封面标题候选.md → 填 book.yaml 的 cover_title）")
    n_sheet = sum(1 for nm in props if prop_file(d, nm))
    if not ok(d / "outline.md"):
        step = f"把大纲内容存进 outline.md（手动模式见 manual_prompts/01_大纲提示词.txt），再执行 python3 pipeline.py storyboard {name}"
    elif not ok(d / "storyboard.md"):
        step = f"python3 pipeline.py storyboard {name}"
    elif np < n and props and n_sheet < len(props):
        step = f"（可选）python3 pipeline.py props {name}  给反复出现的物品生成设定图 → 再 python3 pipeline.py prompts {name}"
    elif np < n:
        step = f"python3 pipeline.py prompts {name}"
    elif ni < n:
        step = f"python3 pipeline.py images {name}"
    elif not pdf:
        step = f"python3 pipeline.py assemble {name}"
    else:
        step = "全部完成，可以发布小红书了"
    print(f"  ▸ 下一步：{step}\n")

# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="绘本流水线")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("styles", help="查看全部预设")
    sub.add_parser("check", help="环境自检（Key/模型/字体/参考图）")

    p = sub.add_parser("new", help="创建新书+生成大纲")
    p.add_argument("name", nargs="?", default="")
    p.add_argument("--style", default=""); p.add_argument("--palette", default="")
    p.add_argument("--theme", default=""); p.add_argument("--structure", default="")
    p.add_argument("--idea", default="", help="一两句话的故事想法")
    p.add_argument("--yes", action="store_true", help="跳过所有确认")

    p = sub.add_parser("storyboard", help="大纲→分镜表")
    p.add_argument("name")

    p = sub.add_parser("prompts", help="分镜→逐页提示词+粘贴清单+封面标题候选")
    p.add_argument("name")

    p = sub.add_parser("images", help="生图（自动/手动/占位）")
    p.add_argument("name")
    p.add_argument("--only", default="", help="只生成这几页，例：3,7")
    p.add_argument("--force", action="store_true", help="重新生成并覆盖已有页（配合--only可只重做指定页）")
    p.add_argument("--mock", action="store_true", help="生成灰色占位图（测试汇出，零费用）")
    p.add_argument("--yes", action="store_true", help="跳过费用确认")

    p = sub.add_parser("props", help="道具设定图：反复出现的物品每个一张设定图，保证每页长得一样")
    p.add_argument("name")
    p.add_argument("--only", default="", help="只生成这几个道具，例：自行车,雨伞")
    p.add_argument("--force", action="store_true", help="重新生成并覆盖已有的道具设定图")
    p.add_argument("--yes", action="store_true", help="跳过费用确认")

    p = sub.add_parser("assemble", help="智能排版烙字+PDF+发布素材")
    p.add_argument("name")
    p.add_argument("--relayout", action="store_true", help="换一种排版（重新随机版式种子）后重新烙字")

    p = sub.add_parser("stylegrid", help="生成《风格对照图》：每种画风×推荐色系用同一个画面各画一张，拼成参考图")
    p.add_argument("--force", action="store_true", help="重新生成全部样图（覆盖旧图）")
    p.add_argument("--only", default="", help="只重画这几种画风，例：--only 极简认知,韩系简约")
    p.add_argument("--yes", action="store_true", help="跳过费用确认")

    p = sub.add_parser("fonts", help="生成字体样张（看每款字体的实际效果，方便挑）")
    p.add_argument("name", nargs="?", default="", help="可选：书名（用这本书的真实标题和配文做样张）")

    p = sub.add_parser("status", help="查看进度")
    p.add_argument("name")

    args = ap.parse_args()
    cfg = cfg_load()
    yes = getattr(args, "yes", False)

    if args.cmd == "styles":
        cmd_styles(args, cfg)
    elif args.cmd == "check":
        cmd_check(args, cfg)
    elif args.cmd == "new":
        cmd_new(args, cfg)
    elif args.cmd == "storyboard":
        cmd_storyboard(args, cfg)
    elif args.cmd == "prompts":
        cmd_prompts(args, cfg)
    elif args.cmd == "images":
        cmd_images(args, cfg, yes=yes)
    elif args.cmd == "props":
        cmd_props(args, cfg, yes=yes)
    elif args.cmd == "assemble":
        cmd_assemble(args, cfg)
    elif args.cmd == "stylegrid":
        cmd_stylegrid(args, cfg, yes=yes)
    elif args.cmd == "fonts":
        cmd_fonts(args, cfg)
    elif args.cmd == "status":
        cmd_status(args, cfg)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已取消")
