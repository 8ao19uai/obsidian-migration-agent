# Obsidian 内部链接格式

Obsidian 笔记可以用 Wikilink 或 Markdown 链接访问其他笔记及附件。为了方便其他 Markdown 工具读取，可以在 Files and Links 设置里切换为生成 Markdown 链接。Markdown 链接地址可对特殊字符做 URL 编码，例如用 `%20` 表示文件名中的空格。

# Obsidian 文件嵌入

Obsidian 通过在内部链接前加感叹号来嵌入附件或笔记。例如 `![[camera.png]]` 会在 Obsidian 正文显示图片。迁移诊断时，应首先识别它使用的是 Obsidian 嵌入写法，再查目标平台的 Markdown 图片语法。

# Obsidian 附件存放位置

图片等附件保存在文件系统中。Obsidian 可以把新附件放在库根目录、指定目录、当前笔记目录，或当前目录的子目录。复制或拖入时生成的链接应和附件真实存放地址一起核对。
