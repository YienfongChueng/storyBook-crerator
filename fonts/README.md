# 字体说明

`assemble`（烙字汇出）要用字体文件。本目录已装好 **9 款中文字体**，全部是 **SIL Open Font License 1.1 开源协议**——可免费商用、可修改，做小红书账号放心用。各字体的授权原文存在 `licenses/` 里。

## 先看效果再选

```bash
python3 pipeline.py fonts            # 通用示例句
python3 pipeline.py fonts 小布认识水果   # 用这本书自己的标题和配文做样张
```

会生成 `fonts/字体样张.png`，每款字体各写一遍，打开挑就行。

## 怎么用

在风格预设或主题预设里填**字体名**（`presets/styles/某风格.yaml` 或 `presets/themes/某主题.yaml` 的 `fonts:` 三行）：

```yaml
fonts:
  cover_title: 站酷庆科黄油体     # 封面主标题
  cover_subtitle: 寒蝉全圆体      # 封面副标题
  body: 寒蝉全圆体粗              # 内页配文；名字后加「粗」= 用粗体文件
```

改完重跑 `python3 pipeline.py assemble 书名` 即生效（不用重新生图）。

## 内置字体（名字要一字不差地填）

| 字体名 | 风格 / 适合用在哪 | 收录汉字 | 来源 |
|---|---|---|---|
| 站酷快乐体 | 活泼手绘卡通，字形略歪扭（认知/游戏类主题的默认字体） | 6766 个常用字 | [Google Fonts](https://github.com/google/fonts/tree/main/ofl/zcoolkuaile) · [站酷](https://www.zcool.com.cn/special/zcoolfonts/) |
| 站酷庆科黄油体 | 粗壮 Q 弹的圆角体，适合封面大标题、重点词 | 9176 | [GitHub](https://github.com/googlefonts/zcool-qingke-huangyou) · [Google Fonts](https://fonts.google.com/specimen/ZCOOL+QingKe+HuangYou) |
| 寒蝉全圆体（可加「粗」） | 笔画全是圆角，最软萌；标题正文都合适 | 12099 | [GitHub](https://github.com/Warren2060/ChillRound) |
| 霞鹜975圆体（可加「粗」） | 圆润清晰的圆黑体，字库最全，最不容易缺字 | 20902（全字库） | [GitHub](https://github.com/lxgw/975Yuan) |
| 小赖字体 | 孩子气的手写涂鸦感 | 20902（全字库） | [GitHub](https://github.com/lxgw/kose-font) |
| 悠哉字体 | 温柔的手写体 | 20902（全字库） | [GitHub](https://github.com/lxgw/yozai-font) |
| 霞鹜漫黑 | 马克笔手写，活泼 | 12773 | [GitHub](https://github.com/lxgw/LxgwMarkerGothic) |
| 霞鹜文楷 | 温柔的手写楷体（治愈水彩 / 复古油画的默认标题字体） | 20902（全字库） | [GitHub](https://github.com/lxgw/LxgwWenKai/releases) |
| 思源黑体 | 清晰易读的黑体（副标题 / 正文的兜底字体） | 常用字齐全 | [GitHub](https://github.com/adobe-fonts/source-han-sans/releases) |

「粗」只有 **寒蝉全圆体** 和 **霞鹜975圆体** 有（写作 `寒蝉全圆体粗`、`霞鹜975圆体粗`）。

## 几个要点

- **缺字会提醒**：某款字体没有某个字时（比如生僻字、emoji），汇出时终端会提示哪一页、哪几个字会显示成方框——换个字体，或改一下用字。
- **黄油体没有间隔号「·」**：脚本会自动换成「•」，副标题和封底落款不受影响。
- **名字填错会提示**：不是内置名字时，终端会列出全部可选项，并用别的字体先顶替，不会出无字版。
- **想加自己的字体**：把 ttf/otf 文件放进本目录，并在 `pipeline.py` 的 `FONT_REGISTRY` 里登记一行：`"字体名": (("文件名里的关键词",), {})`。关键词要写具体（同一作者的多款字体靠它区分）。
- **文件要完整**：字体文件较大（几 MB 到 20 多 MB），下载被中断会产生"能加载但画不出字"的坏文件。脚本每次都会**实际渲染测试**，坏文件会被跳过并提示重新下载。

## 文件清单

| 文件 | 是哪款 |
|---|---|
| `ZCOOLKuaiLe-Regular.ttf` | 站酷快乐体 |
| `ZCOOLQingKeHuangYou-Regular.ttf` | 站酷庆科黄油体 |
| `ChillRoundFRegular.ttf` / `ChillRoundFBold.ttf` | 寒蝉全圆体 / 寒蝉全圆体粗 |
| `LXGW975YuanSC-400W.ttf` / `LXGW975YuanSC-700W.ttf` | 霞鹜975圆体 / 霞鹜975圆体粗 |
| `Xiaolai-Regular.ttf` | 小赖字体 |
| `Yozai-Regular.ttf` | 悠哉字体 |
| `LXGWMarkerGothic-Regular.ttf` | 霞鹜漫黑 |
| `LXGWWenKai-Regular.ttf` | 霞鹜文楷 |
| `NotoSansSC-var.ttf` | 思源黑体 |
| `字体样张.png` | `python3 pipeline.py fonts` 生成的样张 |
| `licenses/` | 9 款字体的授权原文（SIL OFL 1.1） |
