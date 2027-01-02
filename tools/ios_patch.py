#!/usr/bin/env python3
"""iOS 侧载 / 内置插件补丁。

iOS 版复用鸿蒙运行时，插件管理器在引擎层直接拒绝安装/更新/卸载
（[OHOS_PLUGIN_UNSUPPORTED]），所以 App 侧自己把本地 .tgz 铺进
`profiles/web/node_modules/<name>` 并登记进 profile 清单，重启引擎即可加载。

本脚本做三件事：
1. 写入 `state/plugins/plugin_sideload.dart`（解包 + 登记 + 移除）。
2. 把 `assets/bundled_plugins/*.tgz` 拷进 App 资源，并在首次启动引擎后自动落盘。
3. 改插件页：iOS 上的「从本地导入」走侧载，详情页的「卸载」改成本地删除。

用法：python3 tools/ios_patch.py <仓库根目录>
"""
import pathlib
import shutil
import sys

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else '.')
SCREEN = ROOT / 'app/lib/ui/plugins/plugins_screen.dart'
ACTIONS = ROOT / 'app/lib/ui/plugins/plugin_actions.dart'
MAIN = ROOT / 'app/lib/main.dart'
PUBSPEC = ROOT / 'app/pubspec.yaml'
SIDELOAD = ROOT / 'app/lib/state/plugins/plugin_sideload.dart'
BUNDLED = ROOT / 'app/lib/state/plugins/bundled_plugins.dart'
ASSET_SRC = pathlib.Path(__file__).resolve().parent.parent / 'assets/bundled_plugins'
ASSET_DST = ROOT / 'app/assets/bundled_plugins'

SIDELOAD_SRC = r'''import 'dart:convert';
import 'dart:io';
import 'dart:typed_data' show Uint8List;

import 'package:archive/archive_io.dart';

import '../../share_code/guest_fs.dart';
import 'local_plugin_archive.dart';

/// iOS 上引擎把安装/更新/卸载整条链路拒绝掉了，这里绕开插件管理器：
/// 把本地 npm tarball 直接铺进 `profiles/web/node_modules/<name>`，
/// 再登记进 profile 清单，重启引擎后由运行时当成已安装插件加载。
class PluginSideloadProblem implements Exception {
  const PluginSideloadProblem(this.message);

  final String message;

  @override
  String toString() => message;
}

class PluginSideloadResult {
  const PluginSideloadResult({required this.name, required this.version, required this.files});

  final String name;
  final String version;
  final int files;
}

const int _archiveLimit = 32 * 1024 * 1024;
const int _tarLimit = 256 * 1024 * 1024;

/// 侧载一个本地 `.tgz`：校验 → 解包 → 登记。调用方负责重启引擎。
Future<PluginSideloadResult> sideloadPlugin(File source) async {
  final guest = await GuestFs.local();
  if (guest == null) throw const PluginSideloadProblem('本机运行时还没准备好');
  final length = await source.length();
  if (length > _archiveLimit) throw const PluginSideloadProblem('包太大（上限 32 MB）');

  final staged = await LocalPluginArchive.stage(source, guest);
  final name = staged.name;
  final version = staged.version;
  final profileDir = guest.dir('${GuestFs.dshHome}/profiles/web');
  if (!profileDir.existsSync()) throw const PluginSideloadProblem('找不到 profile 目录，先启动一次引擎');

  final packageDir = guest.dir('${GuestFs.dshHome}/profiles/web/node_modules/$name');
  if (packageDir.existsSync()) await packageDir.delete(recursive: true);
  await packageDir.create(recursive: true);

  final files = await _extract(guest.file(staged.spec), packageDir.path);
  if (files == 0) throw const PluginSideloadProblem('包里没有可用的文件');
  await registerProfileBundle(name, spec: staged.spec);
  return PluginSideloadResult(name: name, version: version, files: files);
}

/// 删除一个侧载进来的插件：删目录 + 从清单摘掉。返回是否真的删到了东西。
Future<bool> removeSideloadedPlugin(String name) async {
  final guest = await GuestFs.local();
  if (guest == null) return false;
  final packageDir = guest.dir('${GuestFs.dshHome}/profiles/web/node_modules/$name');
  final manifest = guest.file('${GuestFs.dshHome}/profiles/web/package.json');
  final hasDir = packageDir.existsSync();
  if (hasDir) await packageDir.delete(recursive: true);
  if (manifest.existsSync()) {
    final decoded = jsonDecode(await manifest.readAsString());
    if (decoded is Map) {
      final root = decoded.cast<String, dynamic>();
      final rawDeps = root['dependencies'];
      if (rawDeps is Map) {
        final next = <String, dynamic>{...rawDeps.cast<String, dynamic>()};
        next.remove(name);
        root['dependencies'] = next;
      }
      final rawDsh = root['dsh'];
      if (rawDsh is Map) {
        final dsh = <String, dynamic>{...rawDsh.cast<String, dynamic>()};
        final rawProfile = dsh['profile'];
        if (rawProfile is Map) {
          final profile = <String, dynamic>{...rawProfile.cast<String, dynamic>()};
          final rawBundles = profile['bundles'];
          if (rawBundles is List) {
            profile['bundles'] = [
              for (final bundle in rawBundles.whereType<String>())
                if (bundle != name) bundle,
            ];
          }
          dsh['profile'] = profile;
        }
        root['dsh'] = dsh;
      }
      await manifest.writeAsString('${const JsonEncoder.withIndent('  ').convert(root)}\n');
    }
  }
  return hasDir;
}

/// 把 `.tgz` 里的 `package/**` 铺到 [targetRoot]。
/// 解包本身是同步的，落盘改成异步逐个写：开屏动画期间大批同步写盘会把界面卡住。
Future<int> _extract(File archive, String targetRoot) async {
  final tarPath = '$targetRoot.tar';
  final compressed = InputFileStream(archive.path);
  try {
    final output = OutputFileStream(tarPath);
    try {
      final ok = const GZipDecoder().decodeStream(
        compressed,
        output,
        verify: true,
        maxOutputSize: _tarLimit,
      );
      if (!ok) throw const PluginSideloadProblem('解压失败，包可能损坏');
    } finally {
      output.closeSync();
    }
  } finally {
    compressed.closeSync();
  }

  final entries = <(String, Uint8List)>[];
  final directories = <String>[];
  final input = InputFileStream(tarPath);
  try {
    TarDecoder().decodeStream(
      input,
      verify: true,
      keepEntries: false,
      callback: (entry) {
        final parts = entry.name.split('/');
        if (parts.first != 'package') return;
        final rel = parts.skip(1).where((part) => part.isNotEmpty).toList();
        if (rel.isEmpty) return;
        if (rel.any((part) => part == '.' || part == '..') ||
            entry.name.contains(r'\\') ||
            entry.isSymbolicLink) {
          throw const PluginSideloadProblem('包里有不安全的路径');
        }
        final dest = '$targetRoot/${rel.join('/')}';
        if (entry.isFile) {
          entries.add((dest, Uint8List.fromList(entry.content)));
        } else {
          directories.add(dest);
        }
      },
    );
  } on ArchiveException catch (_) {
    throw const PluginSideloadProblem('不是有效的 npm 包');
  } finally {
    input.closeSync();
    final tar = File(tarPath);
    if (tar.existsSync()) tar.deleteSync();
  }

  // 落盘走异步：每写一个文件都把控制权交回事件循环，启动动画不会卡成静止帧。
  for (final path in directories) {
    final dir = Directory(path);
    if (!dir.existsSync()) await dir.create(recursive: true);
  }
  var count = 0;
  for (final item in entries) {
    final file = File(item.$1);
    final parent = file.parent;
    if (!parent.existsSync()) await parent.create(recursive: true);
    await file.writeAsBytes(item.$2);
    count += 1;
  }
  return count;
}

/// 把一个包登记进 profile 清单：写进 dependencies 与 dsh.profile.bundles。
Future<void> registerProfileBundle(String name, {String? spec}) async {
  final guest = await GuestFs.local();
  if (guest == null) throw const PluginSideloadProblem('本机运行时还没准备好');
  final manifest = guest.file('${GuestFs.dshHome}/profiles/web/package.json');
  Map<String, dynamic> root = <String, dynamic>{};
  if (manifest.existsSync()) {
    final decoded = jsonDecode(await manifest.readAsString());
    if (decoded is Map) root = decoded.cast<String, dynamic>();
  }

  final rawDeps = root['dependencies'];
  final dependencies = <String, dynamic>{
    if (rawDeps is Map) ...rawDeps.cast<String, dynamic>(),
    name: 'file:${spec ?? 'node_modules/$name'}',
  };
  root['dependencies'] = dependencies;

  final rawDsh = root['dsh'];
  final dsh = <String, dynamic>{if (rawDsh is Map) ...rawDsh.cast<String, dynamic>()};
  final rawProfile = dsh['profile'];
  final profile = <String, dynamic>{if (rawProfile is Map) ...rawProfile.cast<String, dynamic>()};
  final rawBundles = profile['bundles'];
  final bundles = <String>{
    if (rawBundles is List) ...rawBundles.whereType<String>(),
    name,
  }.toList();
  profile['bundles'] = bundles;
  dsh['profile'] = profile;
  root['dsh'] = dsh;

  await manifest.writeAsString('${const JsonEncoder.withIndent('  ').convert(root)}\n');
}
'''

BUNDLED_SRC = r'''import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart' show rootBundle;
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../runtime/runtime_bridge.dart' show RuntimePhase;
import '../../runtime/runtime_state.dart';
import '../../share_code/guest_fs.dart';
import '../../launch/launch_state.dart';
import '../engine_control.dart';
import 'plugin_sideload.dart';

/// 随包内置的插件：引擎第一次跑起来之后自动落盘到 profile，只跑一次。
/// 换新版本只要替换 assets/bundled_plugins/ 下的 tgz，标记文件按版本号判断。
const List<String> bundledPluginAssets = <String>[
  'assets/bundled_plugins/dsh-infinite-gen-n-3.3.3.tgz',
  'assets/bundled_plugins/dsh-purge-community-1.9.18.tgz',
  'assets/bundled_plugins/dsh-tts-edge-1.0.0.tgz',
];

/// 把 `~/workspace` 里已经解开的插件目录（带合法 `package.json` 的）直接收编进 profile。
/// 这样在手机上给 agent 丢一个文件夹、重开 App 就能装上，不用点任何界面。
Future<int> installWorkspacePluginDirs(GuestFs guest) async {
  final workspace = guest.dir('/root/workspace');
  if (!workspace.existsSync()) return 0;
  var installed = 0;
  final entries = workspace.listSync(followLinks: false);
  for (final entry in entries) {
    if (entry is! Directory) continue;
    final manifest = File('${entry.path}/package.json');
    if (!manifest.existsSync()) continue;
    final Map<String, dynamic> parsed;
    try {
      final decoded = jsonDecode(manifest.readAsStringSync());
      if (decoded is! Map) continue;
      parsed = decoded.cast<String, dynamic>();
    } on Object {
      continue;
    }
    final name = parsed['name'];
    final version = parsed['version'];
    final dsh = parsed['dsh'];
    if (name is! String || version is! String || dsh is! Map || dsh['bundle'] is! Map) continue;
    final target = guest.dir('${GuestFs.dshHome}/profiles/web/node_modules/$name');
    if (File('${target.path}/package.json').existsSync()) continue;
    await target.create(recursive: true);
    await _copyTree(entry, target);
    try {
      await registerProfileBundle(name, spec: 'node_modules/$name');
      installed += 1;
      debugPrint('adopted workspace plugin $name@$version');
    } on Object catch (error) {
      debugPrint('adopt $name failed: $error');
    }
  }
  return installed;
}

Future<void> _copyTree(Directory source, Directory target) async {
  for (final entity in source.listSync(recursive: true, followLinks: false)) {
    if (entity is! File) continue;
    final relative = entity.path.substring(source.path.length + 1);
    final destination = File('${target.path}/$relative');
    final parent = destination.parent;
    if (!parent.existsSync()) await parent.create(recursive: true);
    await destination.writeAsBytes(await entity.readAsBytes());
  }
}

/// 等开屏动画收起来再动引擎和磁盘：启动阶段就在 UI 线程上起引擎、大批写盘，
/// 会把开屏动画卡成一张静止的图（声音照旧在播）。
Future<void> _waitForLaunch() async {
  for (var i = 0; i < 200; i++) {
    final overlay = LaunchController.active.value;
    if (overlay == null ||
        overlay.phase == LaunchPhase.leaving ||
        overlay.phase == LaunchPhase.gone) {
      break;
    }
    await Future<void>.delayed(const Duration(milliseconds: 150));
  }
  await Future<void>.delayed(const Duration(milliseconds: 500));
}

Future<void> autoInstallBundledPlugins(ProviderContainer container) async {
  try {
    await _waitForLaunch();
    for (var tick = 0; tick < 120; tick++) {
      if (container.read(localRuntimeProvider).status.phase == RuntimePhase.running) break;
      await Future<void>.delayed(const Duration(seconds: 5));
    }
    final guest = await GuestFs.local();
    if (guest == null) return;
    final profile = guest.dir('${GuestFs.dshHome}/profiles/web');
    if (!profile.existsSync()) return;
    final marker = guest.file('${GuestFs.dshHome}/profiles/web/.dsh-go-bundled.json');
    final done = <String, String>{};
    if (marker.existsSync()) {
      final decoded = jsonDecode(marker.readAsStringSync());
      if (decoded is Map) {
        for (final entry in decoded.entries) {
          done['${entry.key}'] = '${entry.value}';
        }
      }
    }
    var changed = 0;
    final staging = await Directory.systemTemp.createTemp('dsh-bundled-');
    try {
      for (final asset in bundledPluginAssets) {
        final fileName = asset.split('/').last;
        try {
          final data = await rootBundle.load(asset);
          final file = File('${staging.path}/$fileName');
          await file.writeAsBytes(data.buffer.asUint8List(), flush: true);
          final result = await sideloadPlugin(file);
          if (done[result.name] != result.version) changed += 1;
          done[result.name] = result.version;
        } on Object catch (error) {
          debugPrint('bundled plugin $fileName failed: $error');
        }
      }
    } finally {
      try {
        staging.deleteSync(recursive: true);
      } on Object {
        // 临时目录删不掉不影响启动
      }
    }
    marker.writeAsStringSync(jsonEncode(done));
    changed += await installWorkspacePluginDirs(guest);
    if (changed > 0) await EngineControl.restart(container);
  } on Object catch (error) {
    debugPrint('bundled plugins: $error');
  }
}
'''

UI_METHOD = '''
  /// iOS 侧载：插件管理器在 iOS 上被引擎硬拒，这里直接落盘到 profile。
  Future<void> _sideloadLocalPlugin() async {
    if (_importing) return;
    final messenger = ScaffoldMessenger.maybeOf(context);
    setState(() => _importing = true);
    try {
      final picked = (await FilePicker.pickFiles()).firstOrNull;
      if (picked == null || !mounted) return;
      final path = picked.path;
      if (path == null) throw const PluginSideloadProblem('读不到选中的文件');
      if (!picked.name.toLowerCase().endsWith('.tgz')) {
        throw const PluginSideloadProblem('只支持 npm 打包的 .tgz');
      }
      final result = await sideloadPlugin(File(path));
      messenger?.showBriefNotice(
        '已放入 ${result.name}@${result.version}（${result.files} 个文件），正在重启引擎',
      );
      final restarted = await EngineControl.restart(ProviderScope.containerOf(context, listen: false));
      messenger?.showBriefNotice(restarted ? '引擎已重启，稍后核对插件是否加载' : '引擎没停下来，请到引擎页手动重启');
    } on Object catch (error) {
      messenger?.showBriefNotice('侧载失败：$error');
    } finally {
      if (mounted) setState(() => _importing = false);
    }
  }
'''


def copy_assets() -> None:
    ASSET_DST.mkdir(parents=True, exist_ok=True)
    for tgz in sorted(ASSET_SRC.glob('*.tgz')):
        shutil.copy2(tgz, ASSET_DST / tgz.name)
        print('bundled asset:', tgz.name)


def patch_pubspec() -> None:
    text = PUBSPEC.read_text(encoding='utf-8')
    if 'assets/bundled_plugins/' in text:
        print('pubspec 已包含内置插件资源')
        return
    anchor = '\n  assets:\n'
    if anchor not in text:
        raise SystemExit('找不到 pubspec 的 assets 段')
    text = text.replace(
        anchor,
        anchor + '    # 随包内置的社区插件，首次启动引擎后自动落盘到 profile。\n    - assets/bundled_plugins/\n',
        1,
    )
    PUBSPEC.write_text(text, encoding='utf-8')
    print('pubspec: 已登记内置插件资源')


def patch_screen() -> None:
    text = SCREEN.read_text(encoding='utf-8')
    if '_sideloadLocalPlugin' in text:
        print('plugins_screen.dart 已打过补丁')
        return

    anchor_import = "import '../../state/android_features.dart';\n"
    extra_imports = (
        "import '../../state/engine_control.dart';\n"
        "import '../../state/plugins/plugin_sideload.dart';\n"
    )
    if extra_imports not in text:
        if anchor_import not in text:
            raise SystemExit('找不到导入锚点')
        text = text.replace(anchor_import, anchor_import + extra_imports, 1)

    gate_old = """    final importHost =
        _tab == PluginsTab.installed &&
            ref.watch(operatingSystemProvider) == 'android' &&
            (host?.isLocal ?? false) &&
            (host?.canInstall ?? false)
        ? host
        : null;
"""
    gate_new = """    final operatingSystem = ref.watch(operatingSystemProvider);
    final importHost =
        _tab == PluginsTab.installed &&
            (operatingSystem == 'ios'
                ? (host?.isLocal ?? false)
                : operatingSystem == 'android' && (host?.isLocal ?? false) && (host?.canInstall ?? false))
        ? host
        : null;
"""
    if gate_old not in text:
        raise SystemExit('找不到导入入口门禁')
    text = text.replace(gate_old, gate_new, 1)

    method_anchor = '  Future<void> _importLocal(PluginHost host) async {\n'
    if method_anchor not in text:
        raise SystemExit('找不到 _importLocal')
    text = text.replace(method_anchor, UI_METHOD + '\n' + method_anchor, 1)

    branch_old = """  Future<void> _importLocal(PluginHost host) async {
    if (_importing) return;
"""
    branch_new = """  Future<void> _importLocal(PluginHost host) async {
    if (ref.read(operatingSystemProvider) == 'ios') {
      await _sideloadLocalPlugin();
      return;
    }
    if (_importing) return;
"""
    if branch_old not in text:
        raise SystemExit('找不到 _importLocal 起始')
    text = text.replace(branch_old, branch_new, 1)

    SCREEN.write_text(text, encoding='utf-8')
    print('已为 iOS 打上侧载补丁')


def patch_actions() -> None:
    text = ACTIONS.read_text(encoding='utf-8')
    if 'removeSideloadedPlugin' in text:
        print('plugin_actions.dart 已打过补丁')
        return

    anchor_import = "import '../../state/hosts_state.dart';\n"
    extra = (
        "import '../../state/android_features.dart' show operatingSystemProvider;\n"
        "import '../../state/plugins/plugin_sideload.dart';\n"
    )
    if extra not in text:
        if anchor_import not in text:
            raise SystemExit('找不到 plugin_actions 导入锚点')
        text = text.replace(anchor_import, anchor_import + extra, 1)

    branch_old = """  final route = ModalRoute.of(context);
  if (route != null && !route.isCurrent) return false;
  if (messenger == null || !messenger.mounted) return false;
  Feel.thud();
"""
    branch_new = """  final route = ModalRoute.of(context);
  if (route != null && !route.isCurrent) return false;
  if (messenger == null || !messenger.mounted) return false;
  // iOS 的插件管理器被引擎拒绝，卸载只能由 App 自己删目录、摘清单。
  if (container.read(operatingSystemProvider) == 'ios' &&
      await removeSideloadedPlugin(bundle.name)) {
    Feel.thud();
    messenger.showBriefNotice('已卸载 $title，正在重启引擎');
    unawaited(EngineControl.restart(container));
    return true;
  }
  Feel.thud();
"""
    if branch_old not in text:
        raise SystemExit('找不到 removePluginBundle 锚点')
    text = text.replace(branch_old, branch_new, 1)
    ACTIONS.write_text(text, encoding='utf-8')
    print('已把 iOS 卸载改成 App 本地删除')


def patch_main() -> None:
    text = MAIN.read_text(encoding='utf-8')
    if 'autoInstallBundledPlugins' in text:
        print('main.dart 已打过补丁')
        return
    anchor_import = "import 'state/hosts_state.dart' show HostRef;\n"
    if anchor_import not in text:
        raise SystemExit('找不到 main.dart 导入锚点')
    text = text.replace(
        anchor_import,
        anchor_import + "import 'state/plugins/bundled_plugins.dart' show autoInstallBundledPlugins;\n",
        1,
    )
    branch_old = '    runApp(const ProviderScope(child: DshApp()));\n'
    branch_new = (
        '    final container = ProviderContainer();\n'
        '    runApp(UncontrolledProviderScope(container: container, child: const DshApp()));\n'
        '    unawaited(autoInstallBundledPlugins(container));\n'
    )
    if branch_old not in text:
        raise SystemExit('找不到移动端 runApp 分支')
    text = text.replace(branch_old, branch_new, 1)
    MAIN.write_text(text, encoding='utf-8')
    print('main.dart: 首次启动后自动内置插件')


ERROR_TEXT = ROOT / 'app/lib/state/engine_error_text.dart'
ENGINE_SETTINGS = ROOT / 'app/lib/state/engine_settings_state.dart'


def patch_errors() -> None:
    """设置页报错时带上引擎返回的真实错误码，别再一律说「没能连上引擎」。"""
    text = ERROR_TEXT.read_text(encoding='utf-8')
    if 'startsWith(\'settings/\')' in text:
        print('engine_error_text.dart 已打过补丁')
        return
    anchor = "  _ => null,\n};"
    if anchor not in text:
        raise SystemExit('找不到 engineErrorReason 的兜底分支')
    text = text.replace(
        anchor,
        "  DshRemoteException(:final code)\n"
        "      when code.startsWith('settings/') || code.startsWith('agent-preset/') =>\n"
        "    appL10n.stateSettingsRejected,\n"
        + anchor,
        1,
    )
    ERROR_TEXT.write_text(text, encoding='utf-8')

    settings = ENGINE_SETTINGS.read_text(encoding='utf-8')
    old = "    return appL10n.stateSettingsRejected;"
    if old not in settings:
        raise SystemExit('找不到 describeSettingsError 的返回')
    settings = settings.replace(
        old,
        "    return error.code.isEmpty\n"
        "        ? appL10n.stateSettingsRejected\n"
        "        : '${appL10n.stateSettingsRejected} · ${error.code}';",
        1,
    )
    ENGINE_SETTINGS.write_text(settings, encoding='utf-8')
    print('设置页报错带上真实错误码')


def main() -> None:
    SIDELOAD.parent.mkdir(parents=True, exist_ok=True)
    SIDELOAD.write_text(SIDELOAD_SRC, encoding='utf-8')
    BUNDLED.write_text(BUNDLED_SRC, encoding='utf-8')
    print('已写入 plugin_sideload.dart / bundled_plugins.dart')
    copy_assets()
    patch_pubspec()
    patch_screen()
    patch_actions()
    patch_main()
    patch_errors()


if __name__ == '__main__':
    main()
