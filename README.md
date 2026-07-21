# AstrBot QQ 群文件查找

读取 QQ 的“群文件”面板，而不是只读取聊天消息里出现过的附件。目录浏览采用真正的 `ll` 语义：先列当前目录的直接子项，需要时再进入某个子目录；按关键词找文件时才会像 `find` 一样递归搜索。插件也支持按路径上传、管理员直接删除、新建文件夹和移动文件。

## 兼容性

- AstrBot `aiocqhttp` 平台（OneBot 11）
- SnowLuma：已针对其群文件读取、上传、删除、建文件夹和移动接口适配
- NapCat 等实现：只要实现上述群文件 API 即可；默认 `auto` 策略会在 `file_id` 发送失败后自动改用下载直链

## 安装

把整个 `astrbot_plugin_group_file_finder` 文件夹放进 AstrBot 的 `data/plugins/`，然后重启 AstrBot；也可以在 AstrBot 插件管理页上传本项目的 zip 包。

AstrBot 与 SnowLuma 之间需要使用 `aiocqhttp` 的 OneBot 11 连接。机器人账号必须已经在目标群中，并能看到该群的群文件。

## 使用

```text
/群文件
/群文件 全部
/群文件目录
/群文件目录 aa
/群文件目录 aa/下一层
/群文件 入群指南.pdf
/群文件 教程
/群文件 资料/2026计划.xlsx
/找群文件 文件名带空格.docx
/groupfile report.pdf
/群文件上传
/群文件上传 资料/归档
/群文件删除 资料/旧版.pdf
/群文件刷新
```

不提供关键词，或使用“全部”“所有”“有什么”“有哪些”“*”，只会列出群文件根目录的直接子项，不会展开每个文件夹。使用 `/群文件目录 路径` 逐层进入，例如：

```text
/群文件目录
# 返回 /aa/、/bb/、/zz.txt

/群文件目录 /aa
# 返回 /aa/ccc.text、/aa/qwq.py
```

文件夹路径会从根目录逐层精确解析；读取 `/aa` 时不会顺便读取 `/bb`。

文件名可以带空格。匹配顺序为完整路径、完整文件名、无扩展名文件名、文件名包含和路径包含。只有结果唯一，或精确匹配唯一时才会自动发送；插件不会在多个相似文件之间猜测。

开启 `enable_llm_tool` 后，模型使用 `list_group_file_directory` 逐层浏览、`find_group_file` 递归定位文件。查找只返回路径；用户明确要求发送时才使用 `send_group_file`。

### 上传

引用一条文件消息后发送 `/群文件上传`，默认上传到根目录；追加文件夹完整路径可指定目标：

```text
/群文件上传 资料/归档
```

上传也暴露为 LLM 工具 `upload_group_file`，支持聊天附件和模型在当前工作区生成的文件。插件会解析路径对应的 `folder_id`；如果存在同名文件夹，只列出候选，不会猜测。

工作区文件仅允许从当前会话目录或 AstrBot 临时目录读取，默认上限 20 MB；兼容有无 `astrbot.core.workspace` 的 AstrBot 版本。远程工作区文件会临时下载并在编码后立即清理，再通过 `base64://` 交给协议端。

### 删除

删除默认仅允许 AstrBot 管理员、群主和群管理员。文件必须由完整文件名或完整路径精确匹配，调用后直接删除：

```text
/群文件删除 资料/旧版.pdf
```

### 文件夹与移动

LLM 可以使用 `create_group_file_folder` 在根目录或任意现有子目录下创建文件夹，再用 `upload_group_file` 把附件或工作区文件放进去。`move_group_file` 直接移动已有群文件，不会把文件重新发到聊天。

## 配置建议

- SnowLuma 使用 `send_strategy: auto`。它会优先用已有 `file_id` 重新发布文件，避免重复下载和上传。
- 若协议端不接受带 `file_id` 的文件消息，可改为 `url`。
- 群文件刚有变化但缓存尚未到期时，使用 `/群文件刷新`。
- 需要限制使用范围时填写 `allowed_group_ids`。插件不会从私聊跨群读取文件。
- 同一群的写操作会串行执行；默认不额外冷却，便于连续完成“建文件夹→上传→移动”。
- `upload_admin_only` 默认关闭；`delete_admin_only` 默认开启，不建议关闭。
- 递归搜索缓存默认 30 秒，过期项会自动清理；任何写操作成功后会立即失效该群缓存。

## 用到的 OneBot API

```text
get_group_root_files
get_group_files_by_folder
get_group_file_url
get_group_member_info
send_group_msg
upload_group_file
create_group_file_folder
move_group_file
delete_group_file
```
