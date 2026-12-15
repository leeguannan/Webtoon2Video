/**
 * PATCH v4.86 —— 剧集快切「隐藏已完成」纯函数单测。
 *
 * 覆盖两条判定：
 * - ``isQuickSwitcherEpisodeCompleted``：口径必须与快切行右侧的「X/8」严格一致
 *   （所有阶段 status === 'done' 才算完成；queued / running 永不隐藏）；
 * - ``filterQuickSwitcherEpisodes``：隐藏态下保留未完成话次 + 当前选中话次。
 *
 * 跑法（项目根目录）：
 *   node --test tests/quickSwitcherFilter.test.ts
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  areAllQuickSwitcherEpisodesCompleted,
  filterQuickSwitcherEpisodes,
  isQuickSwitcherEpisodeCompleted,
} from '../src/types/studio.ts';
import type { EpisodeItem, StageId, StageProgress } from '../src/types/studio.ts';

const STAGE_IDS: StageId[] = [
  's0_catalog',
  's1_crawler',
  's2_segmenter',
  's3_vision',
  's4_scriptwriter',
  's5_tts',
  's6_timeline',
  's7_renderer',
];

function makeStages(doneCount: number, total = STAGE_IDS.length): StageProgress[] {
  return STAGE_IDS.slice(0, total).map((id, index) => ({
    id,
    code: `S${index}`,
    label: id,
    phase: 1 as 1 | 2,
    status: index < doneCount ? 'done' : 'pending',
  }));
}

function makeEpisode(
  episodeId: string,
  options: {
    doneCount?: number;
    status?: EpisodeItem['status'];
    episodeNo?: number;
  } = {},
): EpisodeItem {
  const doneCount = options.doneCount ?? 0;
  return {
    episode_no: options.episodeNo ?? 1,
    episode_id: episodeId,
    title: `第 1 话`,
    publish_date: '',
    viewer_url: '',
    is_locked: false,
    selected: false,
    current_stage: 's0_catalog',
    status: options.status ?? 'idle',
    video_duration_ms: 0,
    stages: makeStages(doneCount),
    panels: [],
    beats: [],
    publish_copy: null,
    logs: [],
  };
}

test('8/8 全 done 才算完成', () => {
  assert.equal(isQuickSwitcherEpisodeCompleted(makeEpisode('ep-full', { doneCount: 8 })), true);
});

test('7/8 等部分完成不算完成（保持显示）', () => {
  assert.equal(isQuickSwitcherEpisodeCompleted(makeEpisode('ep-7', { doneCount: 7 })), false);
  assert.equal(isQuickSwitcherEpisodeCompleted(makeEpisode('ep-3', { doneCount: 3 })), false);
  assert.equal(isQuickSwitcherEpisodeCompleted(makeEpisode('ep-0', { doneCount: 0 })), false);
});

test('queued / running 的话次永不视为完成', () => {
  const queued = makeEpisode('ep-queued', { doneCount: 8, status: 'queued' });
  const running = makeEpisode('ep-running', { doneCount: 8, status: 'running' });
  assert.equal(isQuickSwitcherEpisodeCompleted(queued), false);
  assert.equal(isQuickSwitcherEpisodeCompleted(running), false);
});

test('阶段列表为空时不算完成', () => {
  const empty = makeEpisode('ep-empty', { doneCount: 8 });
  empty.stages = [];
  assert.equal(isQuickSwitcherEpisodeCompleted(empty), false);
});

test('隐藏态：过滤掉已完成话次，保留未完成话次', () => {
  const episodes = [
    makeEpisode('ep-done', { doneCount: 8, episodeNo: 1 }),
    makeEpisode('ep-doing', { doneCount: 5, episodeNo: 2 }),
    makeEpisode('ep-todo', { doneCount: 0, episodeNo: 3 }),
  ];
  const visible = filterQuickSwitcherEpisodes(episodes, true, '');
  assert.deepEqual(
    visible.map((ep) => ep.episode_id),
    ['ep-doing', 'ep-todo'],
  );
});

test('隐藏态：当前选中话次即使已完成也保留', () => {
  const episodes = [
    makeEpisode('ep-done', { doneCount: 8, episodeNo: 1 }),
    makeEpisode('ep-doing', { doneCount: 5, episodeNo: 2 }),
  ];
  const visible = filterQuickSwitcherEpisodes(episodes, true, 'ep-done');
  assert.deepEqual(
    visible.map((ep) => ep.episode_id),
    ['ep-done', 'ep-doing'],
  );
});

test('隐藏态：queued / running 的话次立即重新出现', () => {
  const queued = makeEpisode('ep-queued', { doneCount: 8, status: 'queued' });
  const running = makeEpisode('ep-running', { doneCount: 8, status: 'running' });
  const visible = filterQuickSwitcherEpisodes([queued, running], true, '');
  assert.deepEqual(
    visible.map((ep) => ep.episode_id),
    ['ep-queued', 'ep-running'],
  );
});

test('展开态（hideCompleted=false）原样返回全部话次', () => {
  const episodes = [
    makeEpisode('ep-done', { doneCount: 8, episodeNo: 1 }),
    makeEpisode('ep-doing', { doneCount: 5, episodeNo: 2 }),
  ];
  assert.deepEqual(filterQuickSwitcherEpisodes(episodes, false, ''), episodes);
});

test('全部话次都完成时才判定为「本作品已全部完成」', () => {
  const allDone = [
    makeEpisode('ep-1', { doneCount: 8, episodeNo: 1 }),
    makeEpisode('ep-2', { doneCount: 8, episodeNo: 2 }),
  ];
  assert.equal(areAllQuickSwitcherEpisodesCompleted(allDone), true);
});

test('存在未完成话次时不判定为全部完成', () => {
  const mixed = [
    makeEpisode('ep-1', { doneCount: 8, episodeNo: 1 }),
    makeEpisode('ep-2', { doneCount: 7, episodeNo: 2 }),
  ];
  assert.equal(areAllQuickSwitcherEpisodesCompleted(mixed), false);
});

test('running / queued 话次不算完成，因此不算「全部完成」', () => {
  const running = makeEpisode('ep-running', { doneCount: 8, status: 'running' });
  assert.equal(areAllQuickSwitcherEpisodesCompleted([running]), false);
});

test('空作品不算「全部完成」（避免出现 0 话已全部完成）', () => {
  assert.equal(areAllQuickSwitcherEpisodesCompleted([]), false);
});
