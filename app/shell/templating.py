"""Jinja 环境。

模板约定：每个页面把模板放在 `app/pages/<x>/templates/<x>/` 下，
引用时写 `<x>/index.html`。多一层同名目录是为了防止跨页重名
（两个页面都有 index.html 时不会互相覆盖）。

搜索路径 = shell/templates + 每个页面的 templates/，
所以加页面只要新建目录，不用改这里。
"""

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi.templating import Jinja2Templates

from infra.config import settings

SHELL_DIR = Path(__file__).resolve().parent / "templates"
PAGES_DIR = Path(__file__).resolve().parent.parent / "pages"


def _search_paths() -> list[str]:
    paths = [str(SHELL_DIR)]
    paths += [str(p) for p in sorted(PAGES_DIR.glob("*/templates")) if p.is_dir()]
    return paths


def local_time(moment: datetime | None, fmt: str = "%m-%d %H:%M") -> str:
    """把库里那个**朴素 UTC** 时间按 `TIMEZONE` 配置显示出来。

    库里存的全是朴素（无 tzinfo）UTC（见 `domain/accounts/models.py` 的
    `_utcnow`）。直接 `strftime` 等于把 UTC 的数字当本地时间给用户看——
    部署在 America/Chicago 上就差 5 小时，而**没有任何一步会报错**，用户
    只会觉得"这个时间怎么不对"。

    ★ `infra.config.settings().timezone` 在 2026-10-27 之前是一个**一个消费方
    都没有的配置**：`.env` 里明明写着 `TIMEZONE=America/Chicago`，而全站每一个
    显示出来的时间都在按 UTC 显示。这个函数是它的第一个消费方，也应该是唯一
    一个——「一个时间给用户看时长什么样」只该有一个住处。

    时区名拼错时**退回 UTC 而不是抛**：一个页面不该因为配置里一个打错的字就
    整页打不开，而且退回去的是库里本来就存着的那个值，不是编的。
    """
    if moment is None:
        return ""
    try:
        zone = ZoneInfo(settings().timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = UTC
    return moment.replace(tzinfo=UTC).astimezone(zone).strftime(fmt)


_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def static_version(filename: str) -> str:
    """给静态文件 URL 加的 `?v=`——按内容改没改来定，不是按部署时间。

    没有这个的话浏览器自己决定要不要信任缓存的那份 `app.css`：这里的
    `/static/app.css` 响应没给 `Cache-Control`，大部分浏览器正常刷新
    （不是强制刷新）会直接用缓存、连条件请求都不发，结果是"服务端早就
    改好了，页面上愣是看不出来"——2026-12-04 调大 AI 提案面板尺寸时真的
    撞上了这个。用文件 mtime 当版本号：文件没变，这串数字不变，正常刷新
    照常用缓存（没坏），文件一变，URL 跟着变成一个新地址，浏览器没见过
    这个 URL，只能去问服务端要新的。
    """
    try:
        mtime = (_STATIC_DIR / filename).stat().st_mtime
    except OSError:
        return "0"
    return str(int(mtime))


templates = Jinja2Templates(directory=_search_paths())
#: 模板里写 `{{ 某个时间 | local_time }}`。和上面那个函数是同一份实现——
#: 服务端拼句子（比如设置页那条「上次成功 …」要同时给整页和轮询接口用）时
#: 直接调函数，模板里就用这个过滤器。
templates.env.filters["local_time"] = local_time
templates.env.globals["static_version"] = static_version
