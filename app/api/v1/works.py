"""按 PMID 或标题建文献。两条路由，**一个实现**。

存在的理由（用户 2026-10-28）：手里有一份 PubMed 检索结果（几百个 PMID），要一次
灌进某个文库的某个文件夹，不想人工一条条搜。此前唯一的办法是拿账号密码去 POST
网页那张导入表单，再从 HTML 里正则刮 `work-select` 的 value 才知道建了哪些
work——那两件事都不该是接口的样子。

形状是用户定的：

> 「这个可以是 addwork，可以是 import，名字反正就是反应了一个函数」
> 「所有的参数能够这么穿 /api/v1/addwork?term=""&type="title"&dir="testdir/mydir"，
>   这样就非常好记了」
> 「把目前的很多功能都统一成 api/v1/exe?cmd=import&term=""&dir="" 这样的实现」

那个「好记的一条 URL」最后落在 `app/api/v1/exe.py` 的 `cmd=import`——`/addwork`
这个名字只活了一轮就被 `exe` 收掉了（用户：「名字反正就是反应了一个函数」），
因为两个入口干同一件事就是同一个功能两个住处。

    POST /api/v1/exe?cmd=import&term=34069890&dir=testdir/mydir  ← 手打得出来的那条
    POST /api/v1/works   {"items": [… ×500]}                     ← 几百条一次发

两边都只是**编码适配器**：各自把自己那种写法拼成 `list[ItemIn]`，然后调这个文件里
的 `add_works_from_items()`。「添加文献要做哪几步」因此只有一个住处，两条路不可能
长歪——`exe.py` 那一侧是 `_run_import`，它一行业务判断都没有。

这一层只做**编排**（§25.4：跨 feature 的组合归 app），不含业务判断：

    features/metadata_lookup   PMID / 标题 → Record
    features/importing         Record → work（查重、合并、子 job 全在它那儿）
    domain/folders             路径 → folder，work → folder

所以「一条记录怎么进库」和网页导入、zip 导入走的是同一个 `import_parsed_records`。

**词表：接口对外一律叫 `dir`**（入 `dir` / `dir_id` / `create_dir`，回声
`dir_created` / `dir_id` / `dir_path`）。同一个概念在一个接口里只能有一个名字，
而这个名字该是用户要记的那个；库内部仍然叫 folder（`domain/folders`），翻译只
发生在这个文件里。

**每条入口指定文库的方式只有一种**，不给第二种写法：

    /api/v1/exe?cmd=import&library=…   query（和它别的参数一致）
    /api/v1/libraries/{library}/works  路径段（§66）

两种都收的话就得定「路径和 query 不一致时听谁的」，而那个优先级是编出来的。
两处都收 id **或**名字，`exe?cmd=libs` 把能填的值列出来。
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_api_account
from app.api.v1.errors import as_http
from app.api.v1.libraries import resolve_library
from app.shell.deps import db
from domain.folders import (
    add_work_to_folder,
    ensure_folder_path,
    folder_path_of,
    get_folder,
    resolve_folder_path,
)
from features.importing import import_parsed_records
from features.metadata_lookup import fetch_records_by_pmids, find_record_by_title

router = APIRouter()

#: 一次最多多少条。导入是同步跑的，整段攥着 SQLite 的写锁（§12.2），所以必须有个
#: 上限；超了回 413 并说清怎么分批，而不是让别人点什么都卡几分钟。
MAX_ITEMS = 500

#: 「`value` 是什么」这个问题的全部答案，只有这一个住处——JSON 那条路的
#: `ItemIn.type` 和 URL 那条路的 `?type=` 用的是同一个它，所以不可能长歪。
#: 扩展口白捡：加 `"doi"` 之后 `crossref.lookup_by_doi` 已经在那儿了。
ItemType = Literal["pmid", "title"]


def item_type_of(value: str) -> ItemType:
    """没给 `type` 时按值本身定：全是数字就是 PMID，否则当标题。

    这**不是猜**：判据只有一条（`isdigit()`），而且响应里每条都回声 `type`，
    调用方当场看得见服务端认成了什么。全是数字的"标题"确实会被认成 PMID，而
    那一档的结果是「PubMed 没有这个 PMID」——看得见的失败，不是悄悄查错了一篇。
    要钉死就显式传 `type`。
    """
    return "pmid" if value.strip().isdigit() else "title"


class ItemIn(BaseModel):
    """一条待建的文献。`type` 说明 `value` 是什么——**不是**两个可选字段
    （`{pmid?, title?}`），那样"两个都给了听谁的"说不清楚。
    """

    type: ItemType
    value: str = Field(min_length=1)


class AddWorksIn(BaseModel):
    """批量那条路的 body。`dir` 那三个字段和 `exe?cmd=import` 的 query 参数**同名**
    ——同一个概念在一个接口里只能有一个名字。"""

    items: list[ItemIn] = Field(min_length=1)
    #: 从**文库根开始的完整路径**，比如 `"testdir/mydir"`。服务器上是 `f2/f1` 时
    #: 传 `"f1"` 算不匹配（用户 2026-10-28 定的）：「树里哪儿有个叫 f1 的」可以有
    #: 多个答案，而调用方要的是一个确定的文件夹。
    dir: str | None = None
    #: 名字里带 `/` 的文件夹、或者同一层有同名兄弟时，用这个指定。
    dir_id: int | None = None
    #: `dir` 这条路径里缺的那几级**自动建出来**。默认 **False**：路径打错一个字母
    #: 就会多出一个装着几百篇文献的错文件夹，而请求是"成功"返回的。开着的时候
    #: 响应里 `dir_created` 会说实话，调用方看得见。
    #: 只对 `dir` 有意义——一个不存在的 `dir_id` 没法"建出来"。
    create_dir: bool = False


class ItemOut(BaseModel):
    index: int
    type: str
    value: str
    outcome: str
    work_id: int | None = None
    pmid: str | None = None
    #: 只有 `type="title"` 才有：PubMed 报的命中总数。1 是查找，20567 是猜——两者
    #: 都能产出一条记录，调用方必须能分辨（所以这个数要回出去）。
    hit_count: int | None = None
    reason: str | None = None


class AddWorksOut(BaseModel):
    #: 这次有没有**新建**文件夹。`create_dir=true` 时"找到了"和"刚建的"在别处
    #: 长得一模一样，而后者多半意味着路径打错了。
    dir_created: bool = False
    library_id: int
    #: 回一下名字：`library` 收 id 也收名字，回声让调用方当场确认自己打中的是哪个
    #: 库——拿 id 调的时候这是唯一的确认方式。
    library_name: str
    dir_id: int | None = None
    dir_path: str | None = None
    counts: dict[str, int]
    items: list[ItemOut]


def _resolve_target_dir(
    session: Session,
    *,
    library_id: int,
    dir: str | None,
    dir_id: int | None,
    create_dir: bool,
):
    """定出这一批该进哪个文件夹，返回 `(文件夹 | None, 这次有没有新建)`。

    `dir`（路径）和 `dir_id` **必须恰好给一个**：两个都给的话得定一个优先级，而
    那个优先级是编出来的——两个指向不同文件夹时没有哪个答案更对。都不给就是不入
    文件夹，也是合法的。

    `create_dir` 只配 `dir` 用：一个不存在的 `dir_id` 没法"建出来"，收了它再忽略
    掉比报错糟（调用方会以为自己开了而其实没开）。
    """
    if dir is not None and dir_id is not None:
        raise HTTPException(status_code=400, detail="dir 和 dir_id 只能给一个")
    if create_dir and dir is None:
        raise HTTPException(
            status_code=400, detail="create_dir 只能配 dir（路径）用，不能配 dir_id"
        )
    if dir is None and dir_id is None:
        return None, False
    # 异常 → 状态码的翻译在 `errors.as_http` 一处，`exe.py` 走的是同一份。
    with as_http():
        if dir is not None:
            if create_dir:
                return ensure_folder_path(session, library_id=library_id, path=dir)
            return resolve_folder_path(session, library_id=library_id, path=dir), False
        found = get_folder(session, dir_id)
    if found.library_id != library_id:
        # `get_folder` 只认 folder_id，不核对库归属——和页面层
        # `_require_folder_in_library` 同一个理由，这个检查必须在调用方做。
        raise HTTPException(status_code=404, detail="文件夹不存在或不属于这个文库")
    return found, False


def add_works_from_items(
    session: Session,
    *,
    account_id: int,
    library: str | None,
    items: list[ItemIn],
    dir: str | None = None,
    dir_id: int | None = None,
    create_dir: bool = False,
) -> AddWorksOut:
    """**「添加文献要做哪几步」唯一的住处。**公开，给 `exe.py` 的 `cmd=import` 调。

    顺序是承重的：库 → 文件夹 → 取元数据 → 入库 → 入文件夹。文件夹解析在入库
    **之前**，所以路径指不到时整条请求什么都不做——把文献建进库却没进文件夹，
    用户看到"成功"却在文件夹里找不到它们，比当场报错糟得多（变异钉住）。
    """
    if len(items) > MAX_ITEMS:
        raise HTTPException(
            status_code=413,
            detail=f"一次最多 {MAX_ITEMS} 条，这次给了 {len(items)} 条——分批发",
        )
    # 解析和归属校验是同一步：`resolve_library` 只在"我是成员的那些库"里找，所以
    # "不是我的库"和"没有这个库"回的是同一个 404——404/403 的差别本身就是一个
    # 可枚举的信息泄露（和 `app/pages/library/guards.py` 开头那段同一条规矩）。
    resolved = resolve_library(session, account_id, library)
    library_id = resolved.id
    target, dir_created = _resolve_target_dir(
        session, library_id=library_id, dir=dir, dir_id=dir_id, create_dir=create_dir
    )

    # ① PMID 一次全取（一批 200，带摘要）；标题只能逐条查，所以把两类分开。
    pmid_values = [item.value.strip() for item in items if item.type == "pmid"]
    by_pmid = (
        fetch_records_by_pmids(session, account_id=account_id, pmids=pmid_values)
        if pmid_values
        else {}
    )

    # ② 按输入顺序拼出 (原下标, Record)，查不到的当场记一条 not_found。
    results: list[dict] = []
    pending: list[tuple[int, object]] = []
    for index, item in enumerate(items):
        row = {
            "index": index,
            "type": item.type,
            "value": item.value,
            "outcome": "not_found",
            "work_id": None,
            "pmid": None,
            "hit_count": None,
            "reason": None,
        }
        if item.type == "pmid":
            record = by_pmid.get(item.value.strip())
            if record is None:
                row["reason"] = "PubMed 没有这个 PMID"
            else:
                row["pmid"] = record.pmid
                pending.append((index, record))
        else:
            match = find_record_by_title(session, account_id=account_id, title=item.value)
            row["hit_count"] = match.hit_count
            row["pmid"] = match.identifier
            if match.record is None:
                row["reason"] = match.error or (
                    "标题在 PubMed 的 Title 字段里找不到——有错字、被截断、"
                    "或者不是英文时就是这一档"
                )
            else:
                pending.append((index, match.record))
        results.append(row)

    # ③ 真正入库。查重/合并/子 job 全在 features/importing 里，这里不复制判断。
    if pending:
        result = import_parsed_records(
            session,
            account_id=account_id,
            library_id=library_id,
            records=[record for _, record in pending],
            # PubMed 的记录身上没有 keywords，开着只是白跑一次标签池查询。
            apply_keywords=False,
        )
        for (index, _), outcome in zip(pending, result.outcomes, strict=True):
            results[index]["outcome"] = outcome.status
            results[index]["work_id"] = outcome.work_id
            results[index]["reason"] = outcome.reason

    # ④ 入文件夹。`add_work_to_folder` 对同一对 (work, folder) 是幂等的。
    if target is not None:
        for row in results:
            if row["work_id"] is not None:
                add_work_to_folder(
                    session, library_id=library_id, work_id=row["work_id"], folder_id=target.id
                )

    counts = {"total": len(results)}
    for row in results:
        counts[row["outcome"]] = counts.get(row["outcome"], 0) + 1
    return AddWorksOut(
        dir_created=dir_created,
        library_id=library_id,
        library_name=resolved.name,
        dir_id=target.id if target else None,
        dir_path=folder_path_of(session, target.id) if target else None,
        counts=counts,
        items=[ItemOut(**row) for row in results],
    )


@router.post("/works", response_model=AddWorksOut)
@router.post("/libraries/{library}/works", response_model=AddWorksOut)
def add_works(
    body: AddWorksIn,
    library: str | None = None,
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
) -> AddWorksOut:
    """几百条一次发的那条路（JSON）。不带库段就是**默认库**（和网页 `/library`
    落在哪个库是同一个判断）。
    """
    return add_works_from_items(
        session,
        account_id=auth["account_id"],
        library=library,
        items=body.items,
        dir=body.dir,
        dir_id=body.dir_id,
        create_dir=body.create_dir,
    )
