# 达芬奇转Premiere

把达芬奇（DaVinci Resolve）导出的 FCP7 XML 时间线，转成 Premiere Pro 能直接导入的 XML。分场好的时间线不用在 PR 里重剪。

Mac 免费小工具，作者 Jamie｜影视DIT。

## 下载

到本仓库的 Releases 页面下载 `DaVinci2Premiere-mac.zip`，解压后双击「达芬奇转Premiere.app」。

第一次打开如果提示无法验证开发者：右键点 app → 打开 → 再点打开。

## 怎么用

1. 达芬奇里导出时间线 XML（文件 → 导出 → 时间线，选 FCP7 XML）。
2. 双击打开「达芬奇转Premiere」，选刚导出的 XML，转换。
3. 在 Premiere 里导入转好的 XML。

## 需要

- Mac 系统 11 以上
- Python 3（带 Tk 图形界面），没有的话软件会提示安装
- 部分功能需要 ffmpeg

## 命令行

```bash
python3 DaVinci2Premiere.py <达芬奇导出的.xml> [--out FILE] [--mono-dir DIR] [--map FILE] [--force-split] [--no-resolve]
```
