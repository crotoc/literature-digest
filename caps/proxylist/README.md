# caps/proxylist

机构代理地址的静态清单 + 模糊搜索。无表、无网络、不碰数据库。

## 对外承诺

```python
from caps.proxylist import search_institutions, institution_count, Institution, PLACEHOLDER

institution_count()                      # 1002
search_institutions("vanderbilt")        # [Institution(name="Vanderbilt University", alt="", template="http://proxy.library.vanderbilt.edu/login?url=$@")]
search_institutions("")                  # 字母序前 30 条（给「随便翻翻」用）
search_institutions("cal", limit=5)      # 名字开头命中的排前面
```

搜索对**大小写和变音符号**都不敏感（`munchen` 找得到 `München`），用的是和
`caps/bibformats.first_author_sort_key` 同一套 NFKD 归一化。

## 这份清单从哪来，以及边界在哪

从反编译的 Paperpile 扩展 `bg.js`（VPS `/root/pp-bg.js`，1.5.1188 版）里抽的——
它把这张表**整个 bundle 在本地**，字节区间 2211273–2302916 是一张连续的数组。
抽取脚本是 `gen_institutions.py`，**`institutions.json` 是生成的，不要手改**：

```
python3 caps/proxylist/gen_institutions.py /root/pp-bg.js caps/proxylist/institutions.json
```

条目形状 `{url, name, alt}`，1005 条原始数据去重同名后 1002 条，**每一条的
`url` 都带 `$@`**（945 条是 `/login?url=$@`，其余是 `?qurl=` / `wamvalidate` 等变体）。

### 为什么这一张可以整表收，而出版商规则那张不行

`extension/publisher_rules.js` 的头注释里写着**不整表搬** 436 家出版商配置，
理由是 `pdf_restricted_sigs` 那 308 条付费墙文案**合成全局表会产生误判**——一篇
正常 OA 文章会被别家的侧栏词判成没权限。那是一个**功能性风险**。

这张表没有那个风险：每一条是「某所公开院校的 EZproxy 登录地址」这种客观事实，
条目之间互不干扰，选错了最坏结果就是那条代理对你不通——而你本来就只会挑自己
学校那一条。所以这里收全表，当成一个**输入辅助**：真正存下来的是用户选中的那条
模板（`domain/connections` 上 `kind="download_proxy"` 的一行），这张清单只是
省掉手打。

**它不是权威来源，也不保证新鲜**：学校换代理地址我们不会知道。卡片上允许手填，
就是给这种情况留的口子。

## 刻意不做的

- **不校验模板通不通。** 代理通不通要连上去才知道，而代理的登录态只在用户自己的
  浏览器里（服务端看不到），所以那是设置页「测一下」走扩展命令循环的事，见
  `features/fulltext.start_proxy_test`。这个 cap 连网络都不碰。
- **不记得用户选了哪条。** 那是 `domain/connections` 的一行。这个 cap 是无状态的。
- **没有 `find_by_template()`。** 没有调用方需要它——用户从清单里挑时名字和模板
  一起带走，手填时名字本来就是他自己写的。要加等真有调用方再加。
