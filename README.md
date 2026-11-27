# CodexCostMonitor

CodexCostMonitor 是 Windows 上的本地 Codex 用量查看器。它读取 Codex 会话日志，按模型统计文本 Token 和使用次数，显示当前通用周额度进度，并给出按固定尺度计算的美元等价值和整周估算。

## 使用

1. 从 GitHub 的 Releases 下载并解压 Windows x64 便携包。
2. 双击 `CodexCostMonitor.exe`。保留它旁边的 `native-runtime` 目录。
3. 使用默认 Codex 目录，或让程序从 `CODEX_HOME` 指定的目录读取日志。索引数据库写在程序旁的 `data` 里，请解压到有写入权限的位置。

程序读取的是当前机器上指定目录里的 Codex 日志。共享同一个日志目录的账号会计入同一份统计。本工具无需填入 API Key。额度进度来自日志中的观测值，无法可靠估算时界面会给出原因。

## 统计口径

- 通用周额度以 `limit_id=codex`、`window_minutes=10080` 的记录为准。Spark 的独立额度、免费自动审查和外部 DeepSeek API 调用单独排除。
- 美元等价值用于比较本周用量。图像生成按相应周期内文本轮次均价估算。这些数字不等同于 API 消费、订阅账单或服务端积分。

## 从源码构建

发布构建使用 Windows x64、CPython 3.14.6、PowerShell 7.4 或更新版本，以及带 Windows SDK 的 Visual Studio 2022 C++ Build Tools。构建脚本在项目的 `build` 下创建 Python 虚拟环境并安装构建依赖，然后从源码编译原生窗口并打包刷新程序。固定 Python 版本便于核对便携包随附的运行库和许可证。

在项目根目录运行构建命令。

~~~powershell
pwsh -NoProfile -File .\native\build_windows.ps1
~~~

默认产物位于 `build\candidate-native-release`。双击其中的 `CodexCostMonitor.exe` 即可验证。通过 `-CandidateRoot build\candidate-my-build` 可以指定一个新的输出目录。Python 或 VS Build Tools 安装在自定义位置时，可分别传入 `-PythonExe` 和 `-BuildToolsRoot`。

运行测试时使用项目根目录。

~~~powershell
py -3.14 -m unittest discover -s tests
~~~

## 许可证

本项目以 [MIT](LICENSE) 许可证发布。发布包中随附的运行时组件适用各自的许可证。
