// 新收的那 82 家（纯 `match` 的批量那批）：表自洽 + 认得出主机名 + 原语调得通。
//
// `publisherRulesFor` 回的是**数组**（一个地址可能同时命中几家，比如 Atypon
// 那条 116 个 urls 的和某个具体站点），不是单个条目。
import { test } from "node:test";
import assert from "node:assert";
import { PUBLISHER_RULES } from "./publisher_rules.js";
import { applyMatch, publisherRulesFor } from "./extract.js";

test("规则表自洽：每条都有 name/urls，每一步引擎都认识", () => {
  // 逐家验过的二十来家 + 批量收的 82 家纯 match
  assert.ok(PUBLISHER_RULES.length >= 100, `只有 ${PUBLISHER_RULES.length} 条`);
  for (const entry of PUBLISHER_RULES) {
    assert.ok(entry.name, "每条都要有 name");
    assert.ok(Array.isArray(entry.urls) && entry.urls.length > 0, `${entry.name} 没有 urls`);
    for (const re of entry.urls) {
      assert.ok(re instanceof RegExp, `${entry.name} 的 urls 不是正则`);
    }
    for (const rule of entry.rules) {
      assert.ok(rule.steps.length > 0, `${entry.name} 有一条空规则`);
      for (const step of rule.steps) {
        // ★ 加一种 step 就要改这里。2026-11-05 发现它**漏了 `fn`**（⑤.d 加的，
        //   `PUBLISHER_FNS` 那种），于是这条测试从那天起一直是红的——而没人看见，
        //   因为这个文件**不在 `deploy.sh` 的 FILES 里**，VPS 上跑套件根本跑不到它
        //   （deploy 的清理步骤还会把它删掉）。两件一起修：补 `fn`，并把文件收进
        //   FILES。**判据要跟着实现一起改，而且得有人跑它。**
        const known =
          "rewrite" in step || "match" in step || "fn" in step || step.meta === true;
        assert.ok(known, `${entry.name} 有一步引擎不认识：${JSON.stringify(step)}`);
      }
    }
  }
});

// 注意：JSTOR / Ovid / ScienceDirect / Atypon 的 fn 这类**跑不动**的家不在表里
// （生成器只收步骤全部可执行的），所以别拿它们当样本——我第一版就是拿 jstor.org
// 当例子，测试直接红。
test("批量收的那批能按主机名认出来，而且带着规则", () => {
  for (const url of [
    "https://www.hindawi.com/journals/bmri/2020/1234567/",
    "https://www.cambridge.org/core/journals/x/article/y",
    "https://www.wjgnet.com/1007-9327/full/v26/i1/1.htm",  // Baishideng
  ]) {
    const hits = publisherRulesFor(url);
    assert.ok(hits.length > 0, `认不出 ${url}`);
    assert.ok(
      hits.some((e) => e.rules.length > 0),
      `${url} 认出来了（${hits.map((e) => e.name)}）但一条规则都没有`,
    );
  }
});

test("纯 match 的规则就是「从正文里抽地址」，调用原语不炸", () => {
  const hits = publisherRulesFor("https://www.cambridge.org/core/journals/x/article/y");
  const entry = hits.find((e) => e.rules.length > 0);
  const step = entry.rules[0].steps[0];
  assert.ok("match" in step, `第一步应该是 match，实际是 ${JSON.stringify(step)}`);
  // 没有真页面，所以只断言"调得通、返回值形状对"，不断言一定抽中。
  const out = applyMatch(
    '<a href="/core/services/aop-cambridge-core/content/view/x.pdf">',
    step.match,
    "https://www.cambridge.org/",
  );
  assert.ok(out === null || typeof out === "string");
});

test("每一家的 restricted 词表都只属于自己", () => {
  // 不把 308 条付费墙文案合成一张全局表，那条理由的回归（见生成文件头注释）。
  const withWords = PUBLISHER_RULES.filter((e) => (e.restricted || []).length > 0);
  assert.ok(withWords.length >= 2, "没有足够的样本");
  assert.notStrictEqual(withWords[0].restricted, withWords[1].restricted);
});
