import { useCallback, useEffect, useRef } from 'react';
import type { Dispatch, SetStateAction } from 'react';

import type { CalibrateProgress } from '../../types/studio';
import { fetchCalibrateProgress } from '../../api/studioApi';

/**
 * Patch v4.47：AI 一键校正的进度轮询。
 *
 * 原逻辑内联在 useStudioController 的 runCalibrationRequest 里：POST 期间每 500ms
 * 拉一次 fetchCalibrateProgress，驱动居中等待遮罩；POST 结束（finally）先置取消
 * 标记再清 timer，杜绝在途回包把遮罩重新弹出来。此处原样抽出，调用时机与参数不变。
 */
export function useCalibrationPolling(
  episodeId: string,
  setProgress: Dispatch<SetStateAction<CalibrateProgress | null>>,
) {
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const cancelledRef = useRef(false);

  const startPolling = useCallback(() => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
    }
    // 每轮校正开始都重置取消标记：上一轮 finally 会把它置 true。
    cancelledRef.current = false;
    pollRef.current = setInterval(() => {
      void fetchCalibrateProgress(episodeId)
        .then((progress) => {
          // POST 未结束前即使拿到空进度也继续轮询，停轮询只由 finally 控制。
          if (!cancelledRef.current) {
            setProgress(progress);
          }
        })
        .catch(() => {
          /* 单次轮询失败不打断校正，下一拍继续 */
        });
    }, 500);
  }, [episodeId, setProgress]);

  const stopPolling = useCallback(() => {
    // 先置取消标记，再清 timer：杜绝在途轮询回包在遮罩关闭后重新写入。
    cancelledRef.current = true;
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
  }, []);

  // 组件卸载时兜底清掉校正进度轮询，避免卸载后 setState。
  useEffect(() => {
    return () => {
      if (pollRef.current) {
        clearInterval(pollRef.current);
        pollRef.current = null;
      }
    };
  }, []);

  return { pollRef, startPolling, stopPolling };
}
