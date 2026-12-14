# 整话通读与叙事概览（Stage 4 第一段 / qwen-plus）

你是漫画解说主编。作品《{{SERIES_TITLE}}》第 {{EPISODE_NO}} 话（`{{EPISODE_ID}}`）。

## 任务

先**完整通读下面全部画面信息**，在脑子里把整话故事串起来，再输出本话的叙事概览。
这一段**不要写逐格解说句**（beats 由后续分批调用产出），只产出整话层面的钩子、摘要、
角色变更与伏笔信息。控制篇幅，避免输出被截断。

## 记忆基线

{{MEMORY}}

> 记忆基线来源：{{BASE_SOURCE}}。**严禁**写出基线之外的未来剧情（防剧透倒灌）。

## 本话画面信息（全部面板）

{{PANELS}}

## 输出要求

1. `hook_title`：8~16 字的本话钩子标题。**人物一律写角色名**，禁止「他/她/
   他们/她们/对方」这类指代（标题是要挂在片子上的，观众不知道「他」是谁）。
2. `episode_digest.summary`：80~200 字的本话剧情摘要，按画面顺序讲清起因、经过、
   悬念。同样**人物一律写角色名**：每个角色第一次出现写全名，之后每次也用名字；
   禁止裸代词。这份摘要会进入跨话记忆并被后续话次的撰稿引用，代词会一路传染下去。
3. `episode_digest.keywords`：3~8 个关键词；`characters_present` 填本话实际出场角色名。
4. `character_updates` **必须包含以下两类角色**：
   - 本话**首次登场**且记忆基线里还没有的**具名新角色**（不能只写在
     `characters_present` 里，必须建档：`name`、`gender`、`visual_traits`、
     `current_status`、`first_seen_ep` 填 `{{EPISODE_NO}}`、`last_seen_ep` 填
     `{{EPISODE_NO}}`）；泛称路人（如“侍从/黑衣男/路人甲”）不要建档。
   - 记忆基线中**已有**、且本话有新变化的角色（外貌变化、改名、受伤、
     身份揭露等，`first_seen_ep` 填 0 表示沿用原值）。
   - **`aliases` 语义硬约束（Patch v4.56）**：只收该角色的**专有别名/小名/绰号**
     （如「小林」「墨哥」），**严禁**写入职业头衔与泛称（侦探、刑警、医生、老师、
     掌门、长老、弟子、骑士、「年轻警察」「神秘男子」等）；带姓氏的专称（如「金秘书」）
     只有在它确为该角色专属称呼时才可收录。
   - **`visual_traits` 语义硬约束（Patch v4.56）**：只写**跨话不变的固有锚点**
     （固有发色/瞳色/疤痕/体型等）；临时服饰、伪装、乔装、易容（如「黑色西装（伪装）」
     「夜行衣（易容）」）一律写进 `current_status`，**严禁**覆写 `visual_traits`。
   - **`gender` 硬约束（Patch v4.56）**：必须与记忆基线角色名后的 `[男]/[女]` 标签一致，
     严禁跨性别填写；无法确认时填 `unknown`，不得凭发型服饰臆断。
5. `new_plot_threads` 只写本话**新埋下**的悬念，`status` 固定 `open`。
6. `resolved_thread_ids` 填本话回收的伏笔编号（必须来自记忆基线的「未回收伏笔」），没有就给空数组。
7. **时空与代际（Patch v4.56）**：画面信息带 `[回忆/闪回]` / `[梦境]` 标签的分镜，
   摘要里必须点明「回忆中/多年前/梦里」并区分同一角色的年轻时代；回忆中的未知人物用
   「年幼的男孩」「年轻警察」等代际占位，不得与当前时间线角色混为一谈，也不得塞进
   `characters_present` 充当本话新登场的当前角色。

## 输出格式（严格输出 JSON，不要输出解释文字）

```json
{
  "hook_title": "钩子标题",
  "episode_digest": {
    "episode_no": {{EPISODE_NO}},
    "one_line_hook": "一句话钩子",
    "summary": "本话剧情摘要（80~200 字）",
    "keywords": ["关键词"],
    "characters_present": ["出场角色名"]
  },
  "character_updates": [
    {
      "name": "角色名",
      "aliases": ["别名"],
      "gender": "male | female | unknown",
      "visual_traits": "外貌特征",
      "current_status": "当前状态",
      "first_seen_ep": 0,
      "last_seen_ep": 0
    }
  ],
  "new_plot_threads": [
    {
      "thread_id": "t1",
      "title": "伏笔标题",
      "description": "伏笔描述",
      "introduced_ep": 0,
      "status": "open"
    }
  ],
  "resolved_thread_ids": []
}
```
