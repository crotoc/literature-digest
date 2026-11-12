# domain/tags

库内扁平的标签池（没有层级，和 `domain/folders` 的树不同）+ work↔tag 多对
多关联 + 批量打标签 UI 要用的三态聚合。两张表：`tags`、`work_tags`。

## 对外承诺

```python
from domain.tags import (
    TAG_STATES, TagDTO, WorkTagDTO, TagStateDTO,
    TagNotFound, TagNameTaken, WorkTagNotFound,
    create_tag, get_tag, rename_tag, delete_tag,
    list_tags, reorder_tags,
    add_tag_to_work, remove_tag_from_work,
    list_tags_for_work, list_work_ids_for_tag,
    aggregate_states,
)

tag = create_tag(db, library_id=lib.id, name="Machine Learning")  # 重名直接复用已有的
add_tag_to_work(db, library_id=lib.id, work_id=work.id, tag_id=tag.id)

list_tags_for_work(db, work.id)        # [TagDTO, ...]
list_work_ids_for_tag(db, tag.id)      # [work_id, ...]——裸 id，不是 WorkDTO

reorder_tags(db, library_id=lib.id, tag_ids_in_order=[t3.id, t1.id, t2.id])  # 必须是全集

# 批量打标签对话框的"不确定态复选框"数据源
states = aggregate_states(db, library_id=lib.id, work_ids=[w1.id, w2.id, w3.id])
# [TagStateDTO(tag=..., state="all"|"some"|"none"), ...]，覆盖库里每一个标签
```

异常：`TagNotFound`（404）、`WorkTagNotFound`（404）、`TagNameTaken`
（409——改名撞到另一个已存在的标签名）。

## 设计要点

### `create_tag` 为什么重名直接复用已有标签，而不是报错

对应旧单体页面梳理④里的"顺手新建标签再打上"（`manual_tag_new`）：用户在
给文献打标签的输入框里敲一个新名字，可能恰好和库里已有的标签同名（没打算
新建一个重复的，只是不记得已经有了）。如果报错，前端就要先查一遍标签池再
决定调 create 还是直接用现有 id，徒增一次往返；直接幂等返回已有标签，调用
方不需要关心"这个名字是不是已经存在"。真正的改名冲突检查在 `rename_tag`
里（显式操作，用户确实想把一个已有标签改成另一个名字，这时候撞车是需要
报出来的真实冲突，所以 `TagNameTaken` 只出现在这条路径上）。

### 为什么标签池是扁平的，不像文件夹那样允许嵌套

旧单体和架构文档里标签从来没有过层级结构的要求——"标签分组"（AI 分组提案
/手动建组）是 E1/E2 `features/tag_grouping` 要加的能力，而且那是"把多个标签
归到一个组名下"的编排，不改变 `tags` 表本身的形状，所以不下沉成本模块的表
结构变化。

### `reorder_tags` 为什么要求传入全集，不支持只重排一部分

如果只传一个子集，没传的那些标签的新位置是没有定义的——排在最前？最后？
原地不动但要和传入的部分交织出一个新顺序？任何选择都是在猜用户想要什么。
拖拽排序这个操作在 UI 上天然就是"整个列表重新排一遍"，所以直接要求调用方
传整个库的标签 id 全集，不一致就拒绝，没有歧义。

### 三态聚合：为什么覆盖库里*所有*标签，而不是只覆盖已经打在选中文献上的那些

批量打标签对话框需要展示库里全部标签各自的勾选框状态（包括一个都没打过的
标签，状态是明确的 "none"，不是"不显示"），这样用户才能在同一个对话框里
一次性勾上新标签、取消某个"all"的标签。如果只返回命中过的标签子集，UI 还
要自己再查一遍 `list_tags` 做差集，没有必要让调用方做这个合并。`work_ids`
传空列表时全部标签状态都是 "none"——没有文献可比较，谈"全部/部分"没有意义。

### ★ 标签 vs 分组：两层，而且关系是**单向**的

这是本模块里最容易做错的一处，所以单独写下来。两个实体（`tags` /
`tag_groups`）都在这个模块里，但它们不是平级的：**标签是底座，分组是长在它
上面的一层「超功能」。**

| 方向 | 成不成立 | 落点 |
|---|---|---|
| 组上的动作 → 往下作用到成员 | **成立** | `set_tag_group_enabled` 是**唯一**一处：点一下 = 对当前成员各做一次显式赋值，真写进 `Tag.enabled` |
| 标签能不能用 → 去问所属的组 | **不成立，一个字都不问** | 没有任何一处读 `Tag.enabled` 的代码会 join `tag_groups` |

因为第二行不成立，所以**分组这一层坏掉带不坏标签**：组被停用、被删掉、甚至
有一条成员关系指向一条已经不存在的组，标签照样能用、照样在侧栏里列出来（落到
「未分组」那一堆——侧栏判的是"不在任何**已知**组里"而不是"零条成员关系"，
正是为了这一条）。

**为什么不做"读时继承"**（`能用 = tag.enabled and group.enabled`）：

1. "能不能用"会有两个住处；
2. 组停用之后成员的 `enabled` 还写着 1——标签那一行的绿点在说瞎话；
3. 删掉组之后那些标签会凭空复活（没有人点过「启用」）；
4. 每一处"这个标签能不能用"都要 join 一次组表，分组一有问题就把标签筛没了。

**级联是对称的**（停用组 = 成员全停用，启用组 = 成员全启用），代价是组里本来
被单独停用的那一个会跟着启用回来——所以上层必须把"连 N 个标签一起"说出来，
`set_tag_group_enabled` 为此返回那个计数。

**级联只作用于点那一下的成员**：后来才挪进这个组的标签不受那一次点击影响。
组上的开关是**一个动作**，不是一条持续生效的规则。

### ★ 一个标签可以属于多个组（2026-10-22）

数据层是 `tag_group_members`（`UNIQUE(tag_id, group_id)`），不是 `tags` 上的一个
可空外键。**原来是后者**，2026-10-22 改掉——用户的原话是「你要补上多对多啊亲，
这个很重要。我错误的拒绝了这个选择。」

**它的代价是真的，三条**（接受了，不是没想到）：

1. **侧栏不再是分区**：一个标签会在它所属的每个组下各出现一次，所以标签多、
   组又重叠的话，侧栏可能比不分组还长。
2. **「未分组」的判据变了**：不是 `group_id is none`，而是"不属于任何一个**已知**
   组"。这条本来就是侧栏在用的写法（为了扛住指向已删组的脏数据），所以白拿。
3. **停用一个组会把它和别的组共用的那个标签也停掉**（级联只有一个方向，见上面
   那一节）。这件事没有更好的答案：要么级联、要么组上那个开关对共享标签不生效，
   后者更难解释。

**两个方向各有一个"传全集"的入口**，对着页面上两个勾选面板：
`set_tag_groups(tag_id, group_ids=…)`（标签那一行）和
`set_group_members(group_id, tag_ids=…)`（组那一行）。都不是"加一个/减一个"——
那两个面板是从一屏可能已经过期的 HTML 上勾的（§39.G2 同一条）。

**AI 分组提案落地只用 `add_tag_to_group`**，不传全集：一条提案说的是"这几个标签
属于这个组"，它没资格替用户决定"它们不属于别的任何组"。

**查成员关系一律走那两个"一条查询"的批量函数**（`list_tag_group_ids` /
`list_group_member_ids`）。`TagDTO` 上**刻意没有** `group_ids` 字段：加上去的话
每次 `list_tags` 都挂一个 N+1，而标签池和侧栏都是整页渲染的一部分。

### 删一个组 vs 停用一个组

| | 成员关系 | `Tag.enabled` | 可撤销 | 要勾确认 |
|---|---|---|---|---|
| 停用组 | 一条都不删 | 成员全部跟着停用 | 点「启用」全回来 | 不要（§10.4） |
| 删掉组 | 这个组的那些行删掉 | **不动** | 归属没法一键恢复 | **要** |

两者都不删标签。删除要勾确认、停用不用，判据就是上面那一列。

### 为什么不认识 `domain.works`

和 `domain/folders` 的理由完全一样：`WorkTag.work_id` 是跨 domain 的裸整数，
`list_work_ids_for_tag` 只返回 `int`，展开成完整文献记录是调用方
（`library_browse`）的工作。

## 依赖方向

`infra/db`（`Base`、`new_memory_session`）+ `infra/errors`（`NotFound` /
`AppError`）。**不依赖任何其它 domain / adapters / features**。

## 刻意裁剪的范围

| 不做 | 归谁 |
|---|---|
| AI 分组提案 / AI 重复标签合并 | `features/tag_grouping`（**分组这个实体本身在本模块里**，2026-10-21 加的；那边只管「该怎么分」的提案，和把提案落下来） |
| 标签名大小写不敏感去重（"ML" 和 "ml" 视为同一个标签） | v1 按精确字符串匹配；真要做需要先定义规范化规则（casefold？locale？），和 `caps/slug` 的职责有重叠但语义不同，不预先猜 |
| 批量打标签/去标签的编排（含进度上报） | `features/organizing` |
| 按标签筛选文献列表、AND 筛选、点标签文字单标签筛选 | `features/library_browse` |
| 验证 `work_id` 对应的文献确实存在 | 调用方职责（本模块不 import `domain.works`） |
