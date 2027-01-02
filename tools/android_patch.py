#!/usr/bin/env python3
"""Android 版改造：把原作者信息全部换成 ThalynnX，删掉作者个人渠道（B站/X/官网），
内置自建 Edge TTS 插件。

跑在 dsh-go-build 的 workflow 里，作用于刚 clone 下来的 dsh-Go 源码。
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil

ROOT = pathlib.Path.cwd()
APP = ROOT / "app"

OLD_PKG = "io.github.ccch1mneyyy.dsh_app"
NEW_PKG = "io.github.thalynnx.dshgo"
OLD_PKG_PATH = pathlib.Path("io/github/ccch1mneyyy/dsh_app")
NEW_PKG_PATH = pathlib.Path("io/github/thalynnx/dshgo")

TEXT_SUFFIXES = {".dart", ".kt", ".kts", ".java", ".xml", ".arb", ".yaml", ".yml", ".json", ".md", ".gradle", ".properties", ".txt", ".pro", ".cfg", ".sh", ".cmake", ".cpp", ".h"}

# 原作者的所有标识 → 用户自己的
REPLACEMENTS = [
    (OLD_PKG, NEW_PKG),
    ("ccch1mneyyy", "ThalynnX"),
    ("ccchimneyyy", "ThalynnX"),
    ("cccch1mneyyyy", "ThalynnX"),
    ("chimneys.ai", "github.com/ThalynnX"),
    ("dsh.r2049.cn", "github.com/ThalynnX"),
    ("go\\.chimneys\\.ai", "go.thalynnx.dev"),
    ("AppInfo.authorWebsiteHost", "AppInfo.officialRepoHost"),
    ("AppInfo.authorWebsiteUrl", "AppInfo.officialRepoUrl"),
    ("AppInfo.authorBilibiliName", "AppInfo.author"),
    ("AppInfo.authorBilibiliUrl", "AppInfo.authorGithubUrl"),
    ("AppInfo.authorXHandle", "AppInfo.author"),
    ("AppInfo.authorXUrl", "AppInfo.authorGithubUrl"),
]


def move_kotlin_dirs() -> None:
    for base in APP.glob("android/app/src/*/"):
        src = base / "kotlin" / OLD_PKG_PATH
        if not src.is_dir():
            continue
        dst = base / "kotlin" / NEW_PKG_PATH
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            shutil.rmtree(dst)
        shutil.move(str(src), str(dst))
        # 清掉空的旧目录
        walker = src.parent
        while walker.exists() and walker != base / "kotlin" and not any(walker.iterdir()):
            walker.rmdir()
            walker = walker.parent
        print("moved", src.relative_to(ROOT))


def rewrite_texts() -> None:
    changed = 0
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix not in TEXT_SUFFIXES:
            continue
        if "/.git/" in str(path) or "/build/" in str(path):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        new = text
        for old, repl in REPLACEMENTS:
            new = new.replace(old, repl)
        if new != text:
            path.write_text(new, encoding="utf-8")
            changed += 1
    print("rewrote", changed, "files")


def patch_app_info() -> None:
    path = APP / "lib/state/app_info.dart"
    text = path.read_text(encoding="utf-8")
    block = """  /// 本项目的作者与下载渠道（ThalynnX / leo）。
  static const author = 'ThalynnX';
  static const authorGithubUrl = 'https://github.com/ThalynnX';

  static const deepseekPlatform = 'https://platform.deepseek.com/api_keys';
  static const remoteConsole = 'https://github.com/ThalynnX';

  /// DSH Remote's upstream, credited under the DSH Remote card as its GitHub
  /// handle and name.
  static const remotePluginPackage = 'ds-harness-remote';
  static const remoteProject = 'liguobao/$remotePluginPackage';
  static const remoteProjectUrl = 'https://github.com/$remoteProject';
}"""
    start = text.find("  /// The original DSH Go author")
    if start < 0:
        start = text.find("  static const author =")
    if start < 0:
        print("!! app_info 作者块没找到")
        return
    head = text[:start]
    # 站点常量也要跟着换（原来指 go.chimneys.ai）
    head = re.sub(r"static const officialWebsiteHost = '[^']*';", "static const officialWebsiteHost = 'github.com/ThalynnX';", head)
    head = re.sub(r"static const officialWebsiteUrl = [^;]+;", "static const officialWebsiteUrl = officialRepoUrl;", head)
    path.write_text(head + block + "\n", encoding="utf-8")
    print("patched app_info.dart")


def patch_channels_page() -> None:
    """删掉「作者个人主页」整段（B站 / X / 官网），只留项目本身的 GitHub 下载。"""
    path = APP / "lib/ui/onboarding/official_channels_page.dart"
    text = path.read_text(encoding="utf-8")
    # 作者区块：从 shellOfficialAuthorSection 那一块开始，到下一个 SettingsSection 结束
    marker = "shellOfficialAuthorSection"
    idx = text.find(marker)
    if idx < 0:
        marker2 = "authorBilibiliUrl"
        idx = text.find(marker2)
        if idx < 0:
            print("!! 作者区块没找到，跳过")
            return
    # 往前退到该 SettingsSection 的开头
    section_start = text.rfind("SettingsSection(", 0, idx)
    section_start = text.rfind("FadeSlideIn(", 0, section_start) if section_start > 0 else -1
    if section_start < 0:
        section_start = text.rfind("const SizedBox", 0, idx)
    # 往后找该 section 的收尾 ']),' 之后的逗号
    end = text.find("\n        ),\n", idx)
    if end < 0:
        end = text.find("\n      ),\n", idx)
    if section_start < 0 or end < 0:
        print("!! 作者区块边界没定出来，跳过")
        return
    text = text[:section_start] + text[end + 1 :]
    path.write_text(text, encoding="utf-8")
    print("removed author section from official_channels_page.dart")


def patch_about_page() -> None:
    """关于页删掉 作者官网 / B站 / X 三个入口，只留 GitHub。"""
    path = APP / "lib/ui/settings/about_page.dart"
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    for key in ("'about-author-website'", "'about-author-bilibili'", "'about-author-x'"):
        for i, line in enumerate(lines):
            if key not in line:
                continue
            start = i
            if "_link(" not in line:
                while start > 0 and "_link(" not in lines[start]:
                    start -= 1
            end = i
            if lines[i].rstrip().endswith("),"):
                end = i
            else:
                j = i + 1
                while j < len(lines) and lines[j].strip() != "),":
                    j += 1
                end = j
            del lines[start : end + 1]
            break
    path.write_text("".join(lines), encoding="utf-8")
    print("patched about_page.dart")


def patch_gradle_and_manifest() -> None:
    gradle = APP / "android/app/build.gradle.kts"
    text = gradle.read_text(encoding="utf-8")
    text = text.replace(f'namespace = "{NEW_PKG}"', f'namespace = "{NEW_PKG}"')
    gradle.write_text(text, encoding="utf-8")
    manifest = APP / "android/app/src/main/AndroidManifest.xml"
    mtext = manifest.read_text(encoding="utf-8")
    mtext = re.sub(r'android:label="[^"]*"', 'android:label="DSH Go"', mtext, count=1)
    manifest.write_text(mtext, encoding="utf-8")
    strings = APP / "android/app/src/main/res/values/strings.xml"
    if strings.exists():
        stext = strings.read_text(encoding="utf-8")
        stext = re.sub(r'<string name="app_name">[^<]*</string>', '<string name="app_name">DSH Go</string>', stext)
        strings.write_text(stext, encoding="utf-8")
    print("patched gradle/manifest")


def bundle_tts() -> None:
    """复用 iOS 那套：把 tgz 打成 Flutter asset，启动后自动铺进 profile。"""
    import sys

    sys.path.insert(0, str(ROOT / "tools"))
    import ios_patch  # noqa: E402

    ios_patch.BUNDLED.write_text(ios_patch.BUNDLED_SRC, encoding="utf-8")
    (APP / "lib/state/plugins").mkdir(parents=True, exist_ok=True)
    (APP / "lib/state/plugins/plugin_sideload.dart").write_text(ios_patch.SIDELOAD_SRC, encoding="utf-8")

    dst = APP / "assets/bundled_plugins"
    dst.mkdir(parents=True, exist_ok=True)
    for tgz in ios_patch.ASSET_SRC.glob("*.tgz"):
        shutil.copy2(tgz, dst / tgz.name)
        print("bundled asset:", tgz.name)

    pubspec = APP / "pubspec.yaml"
    ptext = pubspec.read_text(encoding="utf-8")
    if "assets/bundled_plugins/" not in ptext:
        anchor = "  assets:\n"
        assert anchor in ptext, "pubspec 里没有 assets 段"
        ptext = ptext.replace(anchor, anchor + "    - assets/bundled_plugins/\n", 1)
        pubspec.write_text(ptext, encoding="utf-8")

    ios_patch.patch_main()
    print("bundled TTS plugin wired into main.dart")


def main() -> None:
    move_kotlin_dirs()
    rewrite_texts()
    patch_app_info()
    patch_channels_page()
    patch_about_page()
    patch_gradle_and_manifest()
    bundle_tts()
    leftovers = [str(p) for p in APP.rglob("*") if p.is_file() and p.suffix in TEXT_SUFFIXES and "ccch1mneyyy" in p.read_text(encoding="utf-8", errors="ignore")]
    print("残留原作者标识文件数:", len(leftovers))
    for item in leftovers[:10]:
        print("  !", item)


if __name__ == "__main__":
    main()
