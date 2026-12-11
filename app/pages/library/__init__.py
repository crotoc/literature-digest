"""app/pages/library：文献库卷目列表 + 删除/回收站恢复 + 单篇打标签/文件夹/笔记/元数据编辑/附件 + 导出/引用。

本文件只做装配：把同目录各模块的 router 合成一个导出给 shell，外加这份
"这一页的范围和刻意裁剪"的总说明。**路由按"在替用户做哪件事"分模块**，
不是按 HTTP 方法或路径形状分：

| 模块 | 管什么 |
|---|---|
| `page.py` | 库入口重定向、整页渲染、标签三态 AJAX 片段 |
| `state.py` | `ListState`——用户在看的那一屏（视图+排序+页码+全部筛选条件） |
| `context.py` | 列表页模板上下文 |
| `guards.py` | 归属校验（`_require_*`）+ 前置条件（扩展装了没 / AI 连接配了没） |
| `routes_works.py` | 单篇：软删/恢复/笔记/元数据编辑/补全/AI 点评 |
| `routes_tags.py` | 标签：给这一篇打/摘标签 + 侧栏标签排序 |
| `routes_folders.py` | 文件夹：内联新建/加入/移出 |
| `routes_attachments.py` | 附件：上传/下载/查看/删除/设主 |
| `routes_fulltext.py` | 全文：发起/继续/状态轮询 |
| `routes_export.py` | 导出与引用（整库、选区、单条） |
| `routes_import.py` | 导入（工具栏 ＋Add 弹层提交，回片段） |
| `routes_batch.py` | 批量操作分发 |
| `routes_share.py` | 公开分享链接：从选中铸一条、撤销 |
| `routes_chat.py` | AI 聊文献：单篇独立页面，历史/当前/新建会话 + 发消息 |

拆之前这些全在一个 2060 行的 `page.py` 里（32 条路由、52 个顶层函数）。

v1 范围的刻意裁剪：读路径接 features/library_browse 的
list_library_page()——按 view(all/trash) + 排序 + 分页浏览卡片列表。
写路径目前只接 features/organizing 的单项操作（work_ids=[单个 id]）：
软删/恢复、"顺手新建标签再打上"、去掉某一个标签；外加 features/annotating
的笔记读写（list_library_page 的 LibraryCard 已经带了 note 字段，省了
一次额外查询）、标量元数据编辑（标题/年份/期刊或书名/摘要，authors 等
结构化字段不在内）、整库导出（RIS/BibTeX/CSL-JSON 文本文件）和单条
引用（三种格式各自的下载链接；E7 布局重构后卡片内不再单独展示一行
格式化引用串，这个入口并到工具栏的"引用▾"）。

整库导出现在有两种产物：纯文本参考文献文件，和"RIS/BibTeX/CSL-JSON +
附件原文件"的 ZIP（`export_with_attachments_zip`，导出表单的"含附件"
勾选框决定走哪条）——这是计划「③ 导出」里"RIS + PDF ZIP"这一行，之前
没做是因为要等 features/uploading 落地的附件才有意义，现在附件已经有了。
格式化引用串的样式现在接的是 `features.exporting.resolve_citation_style`
（账号→站点→代码默认三级回退，账号级在 app/pages/settings 改），不再
固定写死 APA。LaTeX cite 命令/citation key 复制是多选批量场景
（`cite_keys`/`cite_latex` 天生接收一组 work_ids），接的是独立的
`/l/{slug_and_id}/cite-selection` 路由（不是 `cite_work_route` 那条单篇
路由加分支）——选区机制复用 `batch_action_route`/`export_selection_route`
同一套 `selection_mode`，但两种模式都要经过 `resolve_selection` 而不能
让 explicit 模式直接传 work_ids，理由见该路由自己的 docstring。单篇
加入/移出文件夹接的也是 features/organizing
的单项操作（`bulk_add_to_folder`/`bulk_remove_from_folder`，work_ids=[单个
id]）——它们内部已经用 `_check_work_scope` 校验了 work_id 真的属于传入的
library_id（和 bulk_remove_tag 同一个安全模型），所以这两条路由不需要像
笔记/元数据那样另外调 `_require_work_in_library`。

侧栏筛选（标签 AND 筛选 + 单选文件夹）接的是 `features.library_browse`
早就支持的 `tag_ids`/`folder_id` 参数——`list_library_page` 和背后的
`resolve_selection`（给「两处已定」第 2 条"全选所有筛选结果"用）本来就
认识这两个参数，只是页面层这次才接上，不是重新设计。

筛选条件现在**全程跟着走**：视图/排序/页码 + 标签/文件夹/搜索词/分面/
类型这九个字段打包成 `state.ListState`，每条 POST 路由收一个
`state: ListState = Depends(list_state)`，做完操作 303 回原来那一屏。
表单那边由 `hidden_state()` 宏一次塞全（字段名带 `state_` 前缀，否则会和
路由自己的 `tag_ids`/`folder_id`/`item_type` 撞名，详见 `state.list_state`
的 docstring）。"未归档"
（没有任何文件夹的文献）不支持——`_compile_filter_work_ids` 的
`folder_id` 语义是"属于这个文件夹"，没有"不属于任何文件夹"这个反向
查询。

批量操作（`/l/{slug_and_id}/batch`）接的是 `features.organizing` 的
`bulk_add_tag`/`bulk_remove_tag`/`bulk_add_to_folder`/`bulk_remove_from_folder`/
`bulk_soft_delete`/`bulk_restore`/`purge_works`，选区支持两种
（「两处已定」第 2 条）：页面上**显式勾选**的 checkbox（`work_ids` 原样
提交，`selection_mode="explicit"`，默认），和"全选所有筛选结果"
（`selection_mode="all_filtered"`，当场用 `resolve_selection` 把
`tag_ids`/`folder_id`/`view` 筛选条件展开成 id 列表，同一个请求内完成，
id 不过浏览器）——详见 `batch_action_route` 自己的 docstring。
`work_ids`（explicit 模式下）混进不属于这个库的 id 不需要在页面层单独
挡——`_run_batch` 对每一项单独走 `_check_work_scope`，校验失败只记一条
failed outcome、不中断其余项、不抛到页面层，和 `features/dedupe_review`
那次一样是"feature 自己已经做对了,页面层不需要再包一层"；但
`target_tag_id`/`target_folder_id` 本身不属于这个库时是顶层直接抛
`ValueError`（这两个值只有一份，不逐项校验），页面层接住转成提示。
批量彻底删除（`purge`）额外要求勾选 `confirm_purge`——这个操作不可
撤销，批量放大了误点的影响面，比单篇删除多一道确认合理。批量导出
（`export_selection_route`，只导出选中项而不是整库）、`cite_keys`/
`cite_latex` 批量引用复制（`cite_selection_route`）都已经接上，两条都
复用这同一套 `selection_mode` 机制。

附件接 features/uploading 的单文件上传/整目录批量上传/下载/删除四个
操作，`BlobStore` 实例由 app/shell/deps.py 的 `blob_store()` 依赖注入
（装配层在启动时组出 `BlobStore(LocalFsBackend(...))`，caps/blobstore
自己不认识 adapters/storage，这条线必须在这一层接）。`webkitdirectory`
整目录批量上传接的是 `upload_batch`（保留相对路径，父 job + 每文件
独立成败，瞬时批量粒度），v1 范围裁剪：重名策略固定用默认的
`"rename"`（追加编号），不开 UI 让用户选 ask/overwrite——那是"重名
策略"这个独立决策，不该现在顺带定下来。两处上传调用都把
`naming_template` 传成 `app/pages/settings` 新增的账号级设置
（`resolve_naming_template`）——这是扒功能清单时漏掉的另一个缺口：
`features/uploading` 早就支持按模板重命名附件，只是此前没有任何页面
读取这个设置、也没有把它传进 `upload_file`/`upload_batch`，所以配了也
不生效。
`upload_file`/`remove_attachment`/`download_attachment` 三个函数都只认
`attachment_id`、不核对它是不是真的属于传入的 `library_id`（`upload_file`
内部会查 `work_id` 的库，但 `remove_attachment`/`download_attachment`
两个连 `work_id` 都不查，直接拿 `attachment_id` 查改）——和
`_require_work_in_library` 同一类问题，所以这里也在页面层补了
`_require_attachment_in_library`。

本增量补上"设为 Main PDF"（`domain.attachments.set_main_attachment`）和
内嵌查看（`features.pdf_reading.open_for_view`，只对
`VIEWABLE_CONTENT_TYPES` 白名单内的类型——目前只有 `application/pdf`——
给一个浏览器原生渲染的查看链接，`Content-Disposition: inline`，不是
下载）。`set_main_attachment` 同样只认 `attachment_id`、不核对
`library_id`，复用已有的 `_require_attachment_in_library` 补上这道检查。

卡片补了一行标识符展示（计划「② 引用」"复制 DOI / PubMed ID"）：
`features.library_browse.LibraryCard` 这次加了 `identifiers` 字段
（`domain.works.list_identifiers`，和 tags/folders/attachments 同一种
N+1 展开方式），模板层按 scheme 原样列出（`DOI: 10.1000/xyz` 这种形式），
`user-select: all` 让点一下就能整段选中复制，不额外做剪贴板 JS——和
"复制 BibTeX/CSL-JSON 单条"目前也是靠下载链接而不是剪贴板按钮同一个
克制程度。没有标识符就不渲染这块（和摘要块同一个"有才显示"的判断）。
RIS 导入的 `DO` 字段已经在 `features.importing` 落成 `doi` 标识符，所以
这块不需要新路由就能看到数据。

卡片上的摘要展示（计划「⑤ 单篇操作」"摘要显示"）和"编辑元数据"是两个
独立的点：后者此前已经做了（textarea 默认值回显），但折叠起来的编辑
表单不适合当成"随手展开读一下摘要"的入口，所以模板层补了一个只读的
`<details class="abstract-details">` 块，有摘要才渲染，纯展示不新增
路由（`card.work.abstract` 已经在 `list_library_page` 的 DTO 里）。

卡片新增"从 DOI/PubMed 补全元数据"（`refresh_metadata_route`）——
`features.metadata_lookup` 是本次扒功能清单时漏掉的一个早就完整可用的
feature，一直没有页面调它。这条路由把 `refresh_work_metadata` 的
`transport`/`resolve` 两个 httpx 测试钩子参数经 `app/shell/deps.py` 的
`metadata_lookup_transport`/`metadata_lookup_resolve` 依赖注入接进来——
和 `blob_store()`/`log_file()` 同一条安全规则，不走依赖注入的话，页面层
测试会真的发网络请求打 Crossref/PubMed（见 `deps.py` 里两个函数自己的
docstring）。

URL 用 `/l/<name-slug>-<id>/`——只认尾部数字 id，slug 前缀纯装饰，不校验
是否和库名匹配（库改名后旧链接依然能打开，不需要重定向）。

本增量加了"AI 聊文献"（E6 第二期，`routes_chat.py`）：卡片 AI 区新按钮是
普通链接，跳到独立页面（不是卡片内嵌面板）——这个项目没有 modal 组件，
而聊天需要的历史会话列表+长对话+输入框的空间需求和卡片网格固定宽度不一样。
会话按账号私有。这个模块组合了 `features.pdf_index`（建索引）和
`features.ai_chat`（问答），两个 feature 互不认识，组合只能发生在这一层。
"""
from fastapi import APIRouter

from app.pages.library import (
    page,
    routes_attachments,
    routes_batch,
    routes_chat,
    routes_export,
    routes_folders,
    routes_fulltext,
    routes_import,
    routes_share,
    routes_tags,
    routes_works,
)
from app.shell.registry import NavItem

nav = NavItem(key="library", label="文献库", path="/library", icon="library", order=1)

# 合并顺序无所谓：各模块的路径互不重叠（FastAPI 按注册顺序匹配，只有
# 同一路径的多个声明才会被顺序影响）。
router = APIRouter()
for _module in (
    page,
    routes_works,
    routes_tags,
    routes_folders,
    routes_attachments,
    routes_fulltext,
    routes_export,
    routes_import,
    routes_batch,
    routes_share,
    routes_chat,
):
    router.include_router(_module.router)

__all__ = ["nav", "router"]
