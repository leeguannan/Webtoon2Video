# PATCH v4.69 —— Naver Webtoon 原生抓取 + 全韩语/外语漫画识图直译（跨语言通用）

- 基线提交：`git log --grep="PATCH v4.68"`（`PATCH v4.68 旁白禁「换个句式提前转述」`）
- 涉及范围：`backend/src/core/http_client.py`、`backend/src/stages/s0_catalog.py`、`backend/src/stages/s1_crawler.py`、`backend/src/stages/s3_vision.py`、`backend/prompts/vision_extract.md`、`backend/prompts/vision_extract_batch.md`、`src/components/CatalogView.tsx`、`backend/tests/test_patch_v469_naver_and_kr_translation.py`
- 文档同步：`backend/README.md`（Referer 落点、Stage 0 职责）、`WEBTOON2VIDEO_DEV_SPEC.md`（铁律四第 1 条）
- 验收命令：

      cd backend && /opt/homebrew/bin/ruff check src tests
      cd backend && .venv/bin/python -m pytest tests/test_patch_v469_naver_and_kr_translation.py
      cd backend && .venv/bin/python -m pytest tests/test_s0_catalog.py tests/test_s1_crawler.py
      cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
      cd backend && .venv/bin/python -m pytest -n auto --dist loadfile
      npx tsc --noEmit && npm run build

---

## 一、为什么做这个补丁

v4.68 之前，Stage 0 / Stage 1 只认 `webtoons.com` 一种站点，且 Referer 被写死成
`https://www.webtoons.com/`。换成 Naver Webtoon 的原作后，采集侧有三处直接断链：

| 断点 | 现象 | 根因 |
| :--- | :--- | :--- |
| 入口 URL | 粘贴 `https://comic.naver.com/webtoon/list?titleId=812381` 后作品 ID 退化成 `wt_list` / `wt_detail` | `series_id_from_url` 只认 `title_no=` |
| 目录翻页 | 只抓到第一屏 20 话，后面的话次全丢 | Naver 移动版翻页控件是 `div.paging_type2` 里的一条 `a.btn_next`（**没有页码窗**），`parse_page_urls` 只扫 `div.paginate` 系列，且 `fetch_series_catalog` 未合并 `parse_next_page_url` |
| 观看页取图 | `01_raw/` 里混进 `age_15_white.jpg` 这类分级提示图，正片反而为空 | Naver 正片在 `#toonLayer`（不在既有 `#_imageList` 选择器里）；分级页是同一批 `<img>`，只是路径在 `/static/agerate/` |

另外，Naver 桌面站是前端 SPA，直接抓只会拿到空壳；**只有移动版站点**
（`m.comic.naver.com`）才是完整 SSR HTML。请求头因此必须按域名切换，且需要移动端 UA。

Stage 3 的问题独立存在：识图提示词的「硬约束零」只写了繁体转简体，
对全韩语原作没有任何约束。实测输出里会直接保留 `귀비나리`、`쿵` 这类谚文，
甚至把韩文拟声词当成人名塞进 `speaker_guess`。观众看到的是中文字幕里夹着韩文。

---

## 二、改动一：按域名派生 Referer 与 UA（`src/core/http_client.py`）

`build_client()` 是全项目**唯一**创建 `httpx.AsyncClient` 的位置，
它的默认行为一个字都没改：

```python
DEFAULT_REFERER = "https://www.webtoons.com/"
```

新增的是一层「按域名派生」的辅助函数，Naver 域名的调用方在**单次请求**上覆写即可：

| 符号 | 行号 | 作用 |
| :--- | :--- | :--- |
| `NAVER_REFERER = "https://m.comic.naver.com/"` | `:37` | Naver 移动版站点；桌面站是 SPA，Referer 必须指向能出 HTML 的那个 |
| `NAVER_USER_AGENT` | `:40` | 移动端 Safari UA（`iPhone; CPU iPhone OS 17_4`），移动版站点据此返回完整 SSR |
| `_NAVER_HOST_SUFFIXES` | `:46` | `comic.naver.com` / `image-comic.pstatic.net` / `shared-comic.pstatic.net` |
| `is_naver_url(url)` | `:53` | host 相等或 `endswith("." + suffix)`；`notnaver.example.com` 不算 |
| `referer_for_url(url)` | `:61` | Naver → `NAVER_REFERER`，其余 → `DEFAULT_REFERER` |
| `user_agent_for_url(url)` | `:66` | Naver → `NAVER_USER_AGENT`，其余 → `DEFAULT_USER_AGENT` |
| `headers_for_url(url)` | `:71` | **非 Naver 返回 `{}`**，Naver 返回 `{"Referer": ..., "User-Agent": ...}` |
| `build_client(target_url=...)` | `:82` | 客户端级入口；`target_url` 缺省时行为与旧版完全一致 |

两点设计取舍：

1. **`headers_for_url` 对非 Naver 返回空字典**，而不是返回默认头。
   调用方因此可以统一写 `client.get(url, headers=headers_for_url(url) or None)`，
   不必在 Stage 0 / Stage 1 里判断站点；`webtoons.com` 路径上 `None` 等于完全没传，
   请求头仍然只来自 `build_client` 的注入——「Referer 铁律的唯一归属地」没有被绕开。
2. **`build_client` 里显式传入的 `referer` / `headers` 仍然优先**。
   `if referer == DEFAULT_REFERER:` 才允许被 `target_url` 改写成 Naver 值，
   显式传了别的 Referer 就尊重调用方。

---

## 三、改动二：Stage 0 支持 Naver 目录（`src/stages/s0_catalog.py`）

### 3.1 URL 归一化：先落到「移动版升序列表页」再抓

```python
def _naver_title_id(url: str) -> str | None:   # :141
def normalize_catalog_url(url: str) -> str:    # :150
```

凡是 Naver 站点且带**数字型** `titleId` 的 URL——桌面版 / 移动版、`/webtoon/list` / `/webtoon/detail`——
一律改写成：

```
https://m.comic.naver.com/webtoon/list?titleId={titleId}&sortOrder=ASC
```

`sortOrder=ASC` 保证从第 1 话起顺序拉取；用户直接粘贴阅读页（`&=no=1`）也能进目录。
非 Naver URL（`webtoons.com`、`local://`、空串）**原样返回**。

`series_id_from_url`（`:173`）在 `title_no` 之后接一档 Naver 判断，返回 `nv_812381`；
`series_title_from_url`（`:186`）返回兜底标题 `Naver Webtoon 812381`，
抓取到目录页后会被网页标题（如 `귀비나리`）覆盖。

### 3.2 条目解析：选择器、话号、锁话、占位链接

| 位置 | 改动 |
| :--- | :--- |
| `_EPISODE_ITEM_SELECTORS` | 增加 `ul.section_episode_list > li.item`、`ul.section_episode_list > li` |
| `_EPISODE_LINK_MARKERS` | 增加 `/webtoon/detail`、`/detail?` |
| `_episode_no_from_attr` | 依次读 `data-episode-no` / `data-episodeid` / `data-no` / `data-volume-no` |
| `_episode_no_from_url` | 依次读 `episode_no` / `no` 两个 query，再 `/ep-(\d+)` |
| `_is_locked` | 增加韩文收费标识 `유료만화`、`쿠키` |
| `_TITLE_SELECTORS` / `_DATE_SELECTORS` | 增加 `.title .name` / `.txt_date` |
| `parse_series_title` | 剥 `| WEBTOON` 之后，再按 `:: 네이버웹툰` 与 `- 네이버 웹툰` 切开取首段 |

**付费预告话的 `href="#"` 是这一节最容易踩的坑。** Naver 列表里 `li.item.lock` 条目的链接是
`#`，`urljoin(list_url, "#")` 会把它拼成**目录页自身地址**——下游拿去抓，
就会把目录页当观看页解析。所以新增 `_viewer_url_for()`（`:506`）：

```python
def _viewer_url_for(list_url: str, href: str) -> str:
    if _is_placeholder_href(href):
        return ""
    return urljoin(list_url, href)
```

锁话条目被收成 `is_locked=True, viewer_url=""`，交给 Stage 1 直接跳过（见第五节）。
条目抽取本身收口到 `_record_episode()`（`:518`），同话号先到先得，不再散落在循环里。

### 3.3 翻页：页码窗 + 下一页，两条路都要走

这是本补丁**最关键的修复**。Naver 移动版没有页码窗，只有一条 `a.btn_next`：

| 函数 | 改动 |
| :--- | :--- |
| `parse_page_urls`（`:434`） | 扫描 `div.paginate, ul.paginate, nav.paginate, div.paging_type2`；跳过 `disabled` 与占位链接；**末尾再合并一次 `parse_next_page_url`** |
| `parse_next_page_url`（`:463`） | 识别 `rel` / class 含 `next`、文本 `next` / `>` / `»` / `다음` / `다음 페이지`，以及 `text.startswith("다음")`；**跳过禁用按钮** |
| `_is_disabled_anchor`（`:492`） | 有 `disabled` 属性，或 `class` 含 `disabled`（末页的 `btn_next disabled`） |
| `_is_placeholder_href`（`:500`） | 空串 / `#` 开头 / `javascript:` |

`fetch_series_catalog`（`:692`）在发起请求前先 `start_url = normalize_catalog_url(list_url)`，
ID、标题、`SeriesCatalog.list_url` 全部以归一化后的地址为准（可追溯）。翻页循环里
`parse_page_urls` 与 `parse_next_page_url` **各合并一次**做双保险；每个请求都带
`headers=headers_for_url(url) or None`。

---

## 四、改动三：Stage 1 抓图与分级页过滤（`src/stages/s1_crawler.py`）

| 符号 | 行号 | 改动 |
| :--- | :--- | :--- |
| `parse_image_urls` | `:150` | 容器选择器追加 `#toonLayer, div.toon_view_lst`（既有选择器全部保留） |
| `_NAVER_NON_COMIC_STATIC_RE` | `:68` | 匹配 `/static/(agerate|images)/` 与 `age_(N|all)_(white|black).(jpg|png...)` |
| `is_non_comic_static_url` | `:75` | **`is_naver_url(url) and ...`**——只在 Naver 域名上过滤 |
| `_fetch_and_store` | `:221` | `client.get(url, headers=headers_for_url(url) or None)` |
| `crawl_episode` | `:341` | 同上；并在第 357 行插入锁话短路 |

过滤条件的域名限定是刻意的：这条正则本身也能匹配到任何 CDN 上的 `/static/agerate/`，
但只有在 Naver 图床上它才确定「这是分级提示图而非正片」。加 `is_naver_url` 之后，
`webtoons.com` 与 `local://` 的既有行为零变化。

锁话短路放在 `is_local_url` 判断**之前**：

```python
if episode.is_locked or not (episode.viewer_url or "").strip():
    result.failures.append(
        {"url": episode.viewer_url or "", "error": "该话次为付费/锁定章节，跳过下载"}
    )
    return result
```

`viewer_url` 为空也走这条——它正是 `href="#"` 归一化后的结果。两者合并成一个判断，
是因为对 Stage 1 来说「付费」与「拿不到地址」的处置完全一致：**不发请求**。

---

## 五、改动四：Stage 3 外语直译护栏

### 5.1 提示词：从「繁体转简体」扩到「外语直接意译」

`backend/prompts/vision_extract.md:29` 与 `vision_extract_batch.md:34` 的标题改为
「硬约束零：一律写简体中文 + 外语原版漫画直接意译（Patch v4.13 / v4.69）」，原有四条规则
（简体、繁转简、繁体拟声、专有名词保留）**逐条保留**，新增子节
`### 外语原版漫画（韩语 / 日语 / 英语等）直接上下文意译`（`:36` / `:41`），四条：

| 子条 | 内容 |
| :--- | :--- |
| a) 对白与旁白意译 | 结合神态、气泡尾巴指向与上下文，直接译成自然口语；敬语与称谓按剧情关系意译，不落机翻腔 |
| b) 零外文残留 | `scene_summary` / `dialogues[].text` / `dialogues[].speaker_guess` / `sfx_list` 四字段严禁残留谚文、假名或整句英文 |
| c) 拟声词本地化 | `쿵` / `ドン` / `Bang` → `扑通` / `咚`，动作与情绪结果写进 `scene_summary`；**严禁把外文拟声词当人名** |
| d) 译名锁定 | 沿用 `{{CHARACTERS}}` 名单里已锁定的中文名，禁止同音异字漂移；新角色先给稳定音译或外貌占位 |

另在「片尾非剧情页」判定后补一条（`vision_extract.md:92` / `vision_extract_batch.md:104`）：
韩版分级提示图（`15세 이상`、`전체 이용가`、`19세 이상`、`청소년 이용불가`）、
`NAVER WEBTOON` / `네이버웹툰` 版权警告、作者推广横幅，统一标 `copyright_notice` / `promo_banner`
并置 `is_transition_blank = true`，**绝不把上面的韩文当剧情台词抽取**。

措辞上刻意**不写任何具体作品名**：v4.56 的去偏置断言要求这两份 Prompt 不含具名角色，
示例一律用 `쿵` / `드르륵` 这类通用拟声词。

### 5.2 代码：只告警、不阻断

```python
_HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
def contains_hangul(text: str) -> bool:                              # :171
def panel_untranslated_hangul_fields(panel) -> list[str]:            # :176
def warn_untranslated_hangul(panels) -> list[tuple[str, str]]:       # :197
```

字段覆盖与提示词的四字段一一对应；`speaker_guess` 单独检查，因为「拟声词当人名」正是
从这里漏出去的。落盘前调用一次（`s3_vision.py:2288`，位于 `save_model` 之前）：

- **仅 `logger.warning`**，返回 `(panel_id, 字段名)` 供排查，不抛错、不改写输出。
- 理由是结构契约优先：vision.json 的字段集不变，一条漏译不该让整话失败。
  真正的收敛靠下一轮重跑识图或人工在审核台修正。

---

## 六、改动五：前端文案（`src/components/CatalogView.tsx`）

| 位置 | 改动 |
| :--- | :--- |
| `label` | `Stage 0 作品目录索引（支持 WEBTOON、Naver Webtoon 及 local:// 本地目录）` |
| `placeholder`（`:256`） | `https://www.webtoons.com/.../list?title_no=... 或 https://comic.naver.com/webtoon/list?titleId=...` |

只动文案，布局、状态、事件一律未动。

---

## 七、测试（`backend/tests/test_patch_v469_naver_and_kr_translation.py`，35 条）

全部离线：HTML 是手写的结构片段（贴着真实站点的 class 与属性写），HTTP 走 `respx` mock，
**不发起任何真实外网请求**。

| 分组 | 覆盖 |
| :--- | :--- |
| 一、域名识别 | `is_naver_url` 5 条真值（含图床）+ 5 条假值（含 `notnaver.example.com` 这类子串误判）；`headers_for_url` 对非 Naver 返回 `{}` |
| 二、客户端级请求头 | `build_client(target_url=m.comic.naver.com)` 改写 Referer/UA；缺省调用的 Referer/UA 与旧版逐字相同 |
| 三、URL 归一化 | 桌面/移动 × list/detail 四种 Naver URL 同归一个地址；`webtoons.com` / `local://` / 空串原样 |
| 四、series_id | `nv_812381`；`wt_95` 不变；移动版阅读页不再退化成 `wt_detail` |
| 五、目录解析 | `귀비나리` 标题（`og:title` 与 `<title>` 双格式）、3 条条目话号/日期/观看地址、锁话 `viewer_url == ""` |
| 六、翻页 | `paging_type2` + `btn_next` 合并；末页 `btn_next disabled` 不再产出；`fetch_series_catalog` 跨页抓全 4 话且每请求都带 Naver Referer |
| 七、观看页取图 | `#toonLayer` 取图；分级页过滤；锁话 `crawl_episode` **零请求**（`route.called is False`）；正片请求带 Naver Referer/UA |
| 八、韩文护栏 | `contains_hangul` 正负例；四字段逐项定位；干净面板返回空列表；`warn_untranslated_hangul` 打 WARNING 且不抛错 |
| 九、提示词契约 | 两份 Prompt 逐个断言 10 个关键短语；并复验「简体中文」仍在、v4.56 的「轉寫」不在、「這裡」在 |

第九组的最后三条是**与 v4.13 / v4.56 的联动**：改提示词时若把去偏置措辞或简体规则删掉，
这里会红。

---

## 八、验收（真实输出）

```
cd backend && .venv/bin/python -m pytest tests/test_patch_v469_naver_and_kr_translation.py
→ 35 passed in 0.87s

cd backend && .venv/bin/python -m pytest \
    tests/test_s0_catalog.py tests/test_s1_crawler.py \
    tests/test_patch_v469_naver_and_kr_translation.py \
    tests/test_patch_v413_v414.py tests/test_patch_v456_memory_integrity_and_audit.py
→ 184 passed in 2.24s

cd backend && /opt/homebrew/bin/ruff check src tests
→ All checks passed!

cd backend && .venv/bin/python -m pytest -n auto -m "not slow"
→ 2152 passed in 17.00s

cd backend && .venv/bin/python -m pytest -n auto --dist loadfile
→ 2194 passed in 40.01s

npx tsc --noEmit && npm run build
→ TSC_OK；✓ built in 242ms（index 684.04 kB / gzip 187.33 kB）
```

用例数从 2159 升到 **2194**（+35），测试文件 97 → **98**；`slow` 仍为 42 条。

---

## 九、兼容性与回滚

不新增配置项、不改变既有函数签名（`build_client` 只追加可选关键字参数
`target_url`）、不改变 `catalog.json` / `vision.json` / `EpisodeCatalogItem` 的任何字段。

行为变化只有两处，且都限定在 Naver 域名：

1. Naver 目录页的翻页与条目解析开始生效（此前这些 URL 根本进不来）；
2. Naver 图床上的分级提示图不再落进 `01_raw/`。

`webtoons.com` 与 `local://` 的既有测试一条未改、全部通过；
`test_s0_catalog.py` / `test_s1_crawler.py` 里对 Referer 的逐请求断言仍然逐字成立。

| 回滚粒度 | 操作 | 影响 |
| :--- | :--- | :--- |
| 只停 Naver 采集 | 回退 `http_client.py` + `s0_catalog.py` + `s1_crawler.py` | 提示词与韩文护栏仍在；第一~七组测试红 |
| 只停韩文护栏 | 回退 `s3_vision.py:2288` 那一行调用 | 提示词规则仍在，仅失去 WARNING 体检；第八组会红 |
| 只停提示词 | 回退两份 `vision_extract*.md` | 护栏仍在；第九组会红，且 v4.13 / v4.56 的措辞断言会一并有风险 |
| 全量回退 | 代码 + 提示词 + 前端文案一起回退，并删除 `test_patch_v469_naver_and_kr_translation.py` | 少这个文件会 import 失败 |

与 v4.13 / v4.56 的关系：**本补丁在它们的规则之上追加，不替换**。
「硬约束零」原有的简体四则、去偏置示例约束均逐条保留，第九组测试同时看守三版契约。

---

## 十、遗留与已知边界

- **桌面站仍是 SPA**：不做 JS 渲染，一律归一化到移动版；若 Naver 哪天收掉移动版 SSR，
  这条链路会失效，需要换成官方 API。
- **图床路径变化**：分级页靠 `/static/agerate/` 与 `age_N_white` 两条路径特征过滤，
  Naver 若改目录结构需同步正则（`s1_crawler.py:68`）。
- **韩文护栏只覆盖谚文**：日文假名、整句英文目前靠提示词软约束，没有确定性体检；
  `contains_hangul` 的同类扩展（`contains_kana` 等）留到实际遇到日文原作时再补。
