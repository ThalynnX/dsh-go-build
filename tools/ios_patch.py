#!/usr/bin/env python3
"""iOS 侧载插件补丁。

iOS 版复用了鸿蒙运行时，插件管理器在引擎层直接拒绝安装/更新/卸载
（[OHOS_PLUGIN_UNSUPPORTED]），所以 App 侧自己把本地 .tgz 铺进
`profiles/web/node_modules/<name>` 并登记到 profile 清单，重启引擎即可加载。

用法：python3 tools/ios_patch.py <仓库根目录>
"""
import pathlib
import sys

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else '.')
SCREEN = ROOT / 'app/lib/ui/plugins/plugins_screen.dart'
SIDELOAD = ROOT / 'app/lib/state/plugins/plugin_sideload.dart'

SIDELOAD_SRC = r'''import 'dart:convert';
import 'dart:io';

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

  final files = _extract(guest.file(staged.spec), packageDir.path);
  if (files == 0) throw const PluginSideloadProblem('包里没有可用的文件');
  await _register(guest, name, version, staged.spec);
  return PluginSideloadResult(name: name, version: version, files: files);
}

/// 把 `.tgz` 里的 `package/**` 铺到 [targetRoot]（同步执行，调用方在异步上下文里）。
int _extract(File archive, String targetRoot) {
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

  var count = 0;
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
            entry.name.contains(r'\') ||
            entry.isSymbolicLink) {
          throw const PluginSideloadProblem('包里有不安全的路径');
        }
        final dest = '$targetRoot/${rel.join('/')}';
        if (entry.isFile) {
          Directory(dest).parent.createSync(recursive: true);
          File(dest).writeAsBytesSync(entry.content, flush: true);
          count += 1;
        } else if (!Directory(dest).existsSync()) {
          Directory(dest).createSync(recursive: true);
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
  return count;
}

Future<void> _register(GuestFs guest, String name, String version, String spec) async {
  final manifest = guest.file('${GuestFs.dshHome}/profiles/web/package.json');
  Map<String, dynamic> root = <String, dynamic>{};
  if (manifest.existsSync()) {
    final decoded = jsonDecode(await manifest.readAsString());
    if (decoded is Map) root = decoded.cast<String, dynamic>();
  }

  final rawDeps = root['dependencies'];
  final dependencies = <String, dynamic>{
    if (rawDeps is Map) ...rawDeps.cast<String, dynamic>(),
    name: 'file:$spec',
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


def main() -> None:
    SIDELOAD.parent.mkdir(parents=True, exist_ok=True)
    SIDELOAD.write_text(SIDELOAD_SRC, encoding='utf-8')
    print('已写入 plugin_sideload.dart')
    patch_screen()


if __name__ == '__main__':
    main()
