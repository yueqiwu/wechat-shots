// adbcap.js 单元测试：固定 UI 栏检测（纯算法，无需 DOM）
// 运行：node --test tests\adbcap.test.mjs

import test from 'node:test';
import assert from 'node:assert/strict';
import * as S from '../web/js/stitch.js';
import { detectCropFromShots, planWithSkipTop } from '../web/js/adbcap.js';

const W = 144;

function synthStrip(h, w = W) {
  const g = new Uint8Array(w * h);
  let seed = 0x1020304 + h;
  const rnd = () => {
    seed = (seed * 1664525 + 1013904223) >>> 0;
    return (seed >>> 24) & 0xff;
  };
  for (let i = 0; i < g.length; i++) g[i] = rnd();
  return g;
}

/** 构造带固定顶栏/底栏的滚动帧序列（分析分辨率），返回 {frames, contentStripH, step}。 */
function makeBandedFrames({ topBar = 40, botBar = 32, viewH = 320, step = 223, count = 3, contentStep }) {
  const contentH = viewH - topBar - botBar;
  const s = contentStep || step || Math.round(contentH * 0.9);
  const contentStripH = (count - 1) * s + contentH;
  const strip = synthStrip(contentStripH, W);
  const frames = [];
  for (let k = 0; k < count; k++) {
    const gray = new Uint8Array(W * viewH);
    gray.fill(210, 0, topBar * W); // 顶部固定栏
    gray.set(strip.slice(k * s * W, (k * s + contentH) * W), topBar * W);
    gray.fill(240, (viewH - botBar) * W, viewH * W); // 底部固定栏
    frames.push({ gray, width: W, height: viewH });
  }
  return { frames, contentStripH, step: s, contentH, viewH, topBar, botBar };
}

test('detectCropFromShots：识别顶部状态栏 + 底部输入栏，并按原图像素换算', () => {
  const { frames, topBar, botBar, viewH } = makeBandedFrames({ count: 3 });
  const pxH = 2400;
  const items = frames.map((f) => ({ ...f, pxWidth: 1080, pxHeight: pxH }));
  const crop = detectCropFromShots(items);
  assert.ok(crop, '应检测到固定栏');
  const scale = pxH / viewH; // 7.5
  assert.ok(Math.abs(crop.topPx - topBar * scale) <= 2, `topPx=${crop.topPx}`);
  assert.ok(Math.abs(crop.botPx - (viewH - botBar) * scale) <= 2, `botPx=${crop.botPx}`);
  assert.ok(crop.botPx > crop.topPx);
  assert.equal(crop.scaleY, scale);
});

test('detectCropFromShots：只有顶部固定栏时 botPx = 帧高', () => {
  const { frames, viewH, topBar } = makeBandedFrames({ count: 2, botBar: 0, step: 240, topBar: 48 });
  const items = frames.map((f) => ({ ...f, pxHeight: viewH, pxWidth: W }));
  const crop = detectCropFromShots(items);
  assert.ok(crop);
  assert.ok(Math.abs(crop.topPx - topBar) <= 2);
  assert.equal(crop.botPx, viewH);
});

test('detectCropFromShots：全屏滚动内容（无固定栏）返回 null', () => {
  const step = 100;
  const viewH = 200;
  const strip = synthStrip((2 - 1) * step + viewH, W);
  const frames = [0, 1].map((k) => ({
    gray: strip.slice(k * step * W, (k * step + viewH) * W),
    width: W,
    height: viewH,
  }));
  assert.equal(detectCropFromShots(frames), null);
});

test('detectCropFromShots：重复截图（内容相同）返回 null', () => {
  const { frames } = makeBandedFrames({ count: 3 });
  const same = frames.map((f) => ({ ...f, gray: frames[0].gray.slice() }));
  assert.equal(detectCropFromShots(same), null);
  assert.equal(detectCropFromShots([frames[0]]), null);
});

test('detectCropFromShots：支持裸 Uint8Array + opts 尺寸', () => {
  const { frames, topBar, botBar, viewH } = makeBandedFrames({ count: 2, step: 240 });
  const crop = detectCropFromShots(
    frames.map((f) => f.gray),
    { width: W, height: viewH },
  );
  assert.ok(crop);
  assert.ok(Math.abs(crop.topPx - topBar) <= 1);
  assert.ok(Math.abs(crop.botPx - (viewH - botBar)) <= 1);
});

test('检测到的裁剪框 + planMaster：主图高度≈内容长图（按原图像素缩放）', async () => {
  const band = makeBandedFrames({ count: 6, viewH: 320, step: 223 });
  const pxW = 1080;
  const pxH = 2400;
  // 模拟 analyze 的 static 分支（provider 直接吐分析灰度）
  const provider = {
    kind: 'static',
    frameCount: band.frames.length,
    async sample(items) {
      return items.map((i) => ({ ...band.frames[i], timeUs: i }));
    },
    frameWidth: () => pxW,
    frameHeight: () => pxH,
  };
  const analysis = await S.analyze(provider, { refineRounds: 0, analysisWidth: W });
  assert.equal(analysis.track.bad.length, 0);
  for (let i = 0; i < band.frames.length; i++) {
    assert.ok(Math.abs(analysis.track.pos[i] - i * band.step) <= 2, `第 ${i} 帧位移`);
  }
  const crop = detectCropFromShots(
    band.frames.map((f) => ({ ...f, pxWidth: pxW, pxHeight: pxH })),
  );
  assert.ok(crop);
  const plan = S.planMaster(analysis, crop.topPx, crop.botPx, 2000);
  const scale = pxH / band.viewH; // 7.5
  const expected = band.contentStripH * scale;
  assert.ok(Math.abs(plan.masterH - expected) <= 4, `masterH=${plan.masterH} 期望≈${expected}`);
  assert.equal(plan.topPx, crop.topPx);
  assert.equal(plan.botPx, crop.botPx);
  assert.ok(Math.abs(plan.stats.medianOverlapRatio - 0.1) < 0.05, `实测重叠率=${plan.stats.medianOverlapRatio}`);
  // 分页覆盖整个主图、页间无重叠
  assert.equal(plan.cuts[0], 0);
  assert.equal(plan.cuts[plan.cuts.length - 1], plan.masterH);
  for (let i = 1; i < plan.cuts.length; i++) assert.ok(plan.cuts[i] > plan.cuts[i - 1]);
});

test('detectCropFromShots：状态栏时钟/电量变化时仍能裁掉整条状态栏+标题栏', () => {
  // 状态栏行里有一块会变化的「时钟/电量」区域（约 20% 宽），其余像素不变；
  // 旧实现按「行平均绝对差」会从时钟行开始算内容，导致状态栏+标题栏在长图里重复出现。
  const W2 = 144;
  const viewH = 320;
  const statusH = 16; // 状态栏
  const titleH = 24; // 标题栏
  const topBar = statusH + titleH;
  const botBar = 32;
  const contentH = viewH - topBar - botBar;
  const count = 4;
  const step = Math.round(contentH * 0.7);
  const strip = synthStrip((count - 1) * step + contentH, W2);
  const frames = [];
  for (let k = 0; k < count; k++) {
    const gray = new Uint8Array(W2 * viewH);
    // 状态栏：浅色底 + 变化的小块（模拟时钟数字变化，约占整行 7% 宽）
    gray.fill(235, 0, statusH * W2);
    let seed = 0xabc000 + k * 7919;
    for (let y = 3; y < statusH - 3; y++) {
      for (let x = 8; x < 8 + 10; x++) {
        seed = (seed * 1103515245 + 12345) >>> 0;
        gray[y * W2 + x] = (seed >>> 24) & 0xff;
      }
    }
    // 标题栏：完全固定的浅灰条
    gray.fill(210, statusH * W2, topBar * W2);
    // 滚动内容
    gray.set(strip.slice(k * step * W2, (k * step + contentH) * W2), topBar * W2);
    // 底部固定栏
    gray.fill(240, (viewH - botBar) * W2, viewH * W2);
    frames.push({ gray, width: W2, height: viewH });
  }
  const pxH = 2400;
  const crop = detectCropFromShots(frames.map((f) => ({ ...f, pxWidth: 1080, pxHeight: pxH })));
  assert.ok(crop, '应检测到固定栏');
  const scale = pxH / viewH;
  assert.ok(
    Math.abs(crop.topPx - topBar * scale) <= 4,
    `topPx=${crop.topPx} 应≈${(topBar * scale).toFixed(1)}（状态栏+标题栏都要裁掉）`,
  );
  assert.ok(Math.abs(crop.botPx - (viewH - botBar) * scale) <= 4, `botPx=${crop.botPx}`);
  assert.ok(crop.contentRows >= contentH - 4, `contentRows=${crop.contentRows}`);
});

test('planWithSkipTop：跳过顶部像素后调整 cuts（分段导出用）', () => {
  const plan = { cuts: Int32Array.from([0, 400, 800, 1200]), pageCount: 3, masterH: 1200, topPx: 10 };
  assert.equal(planWithSkipTop(plan, 0), plan, 'skip=0 时原样返回');
  assert.equal(planWithSkipTop(plan, -5), plan, '负数按 0 处理');

  const half = planWithSkipTop(plan, 250);
  assert.deepEqual(Array.from(half.cuts), [250, 400, 800, 1200]);
  assert.equal(half.pageCount, 3);
  assert.equal(half.masterH, 1200);
  assert.equal(half.topPx, 10);

  const aligned = planWithSkipTop(plan, 400);
  assert.deepEqual(Array.from(aligned.cuts), [400, 800, 1200]);
  assert.equal(aligned.pageCount, 2);

  const all = planWithSkipTop(plan, 1200);
  assert.equal(all, null, '整段都在跳过区域时返回 null');
});

test('planWithSkipTop：末页不足一页时跳过整页并保留尾部', () => {
  const plan = { cuts: Int32Array.from([0, 500, 900, 1000]), pageCount: 3 };
  const trimmed = planWithSkipTop(plan, 700);
  assert.deepEqual(Array.from(trimmed.cuts), [700, 900, 1000]);
  assert.equal(trimmed.pageCount, 2);
});
