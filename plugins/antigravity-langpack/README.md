# Antigravity 汉化

在工作台打开「Antigravity 汉化」面板，选择简体中文、繁体中文或其他语言。选择英文可恢复原文。新打开的窗口会自动检测，也可以点击重新扫描。语言设置会应用于本地检测到的多个账号窗口。

## 运行环境和数据流向

使用环境中的 Node.js 22.13 或更高版本，无需安装 npm 依赖。窗口必须已提供本地 DevTools 接口。插件读取当前用户和工作台账号目录里的 Antigravity 端口文件，通过本机回环地址访问窗口列表，使用本地 WebSocket 在打开的页面里应用翻译。面板显示已连接的窗口及标题。插件不修改应用安装文件，不上传界面文字，也不改变模型的回复语言。语言偏好写入用户目录下的 `.config/antigravity-langpack-plugin.json`。

## 资源来源

`langpack/` 内的词典、样式、界面脚本和语言定义来自 [CHANPAJN/antigravity-langpack v1.11.1](https://github.com/CHANPAJN/antigravity-langpack/tree/v1.11.1)，随包提供 [MIT 许可证](LICENSE)。运行时直接使用本地资源，无需下载翻译包。
