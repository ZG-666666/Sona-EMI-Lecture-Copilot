/**
 * LectureLens 纯前端毫秒级自动裁剪、透视拉正与教室投影去灰增强引擎（无外部依赖）。
 *
 * 核心能力：
 * 1. Otsu 自适应阈值 + 外围暗背景采样扩展吸收深色 PPT 标题栏 + 1.5% 内收剃除墙面边丝；
 * 2. 共享 8x8 Homography 双线性插值透视变换管线，同时支持自动裁剪与灯箱四角手动拖拽重算；
 * 3. 可选教室投影去灰增强滤镜（adaptive contrast stretch），压黑文字、提亮灰底，提升昏暗教室斜拍可读性。
 */

function computeOtsuThreshold(hist, total) {
  let sum = 0;
  for (let i = 0; i < 256; i++) sum += i * hist[i];
  let sumB = 0;
  let wB = 0;
  let maxVar = -1;
  let thresh = 140;
  for (let t = 0; t < 256; t++) {
    wB += hist[t];
    if (wB === 0) continue;
    const wF = total - wB;
    if (wF === 0) break;
    sumB += t * hist[t];
    const mB = sumB / wB;
    const mF = (sum - sumB) / wF;
    const between = wB * wF * (mB - mF) * (mB - mF);
    if (between > maxVar) {
      maxVar = between;
      thresh = t;
    }
  }
  return thresh;
}

function solveHomography(srcPts, dstPts) {
  // 求解 8x8 线性方程组 A * h = b，映射目标点 (u, v) -> 原图点 (x, y)
  const A = [];
  const b = [];
  for (let i = 0; i < 4; i++) {
    const u = dstPts[i][0], v = dstPts[i][1];
    const x = srcPts[i][0], y = srcPts[i][1];
    A.push([u, v, 1, 0, 0, 0, -u * x, -v * x]);
    b.push(x);
    A.push([0, 0, 0, u, v, 1, -u * y, -v * y]);
    b.push(y);
  }
  const n = 8;
  for (let col = 0; col < n; col++) {
    let maxRow = col;
    for (let r = col + 1; r < n; r++) {
      if (Math.abs(A[r][col]) > Math.abs(A[maxRow][col])) maxRow = r;
    }
    [A[col], A[maxRow]] = [A[maxRow], A[col]];
    [b[col], b[maxRow]] = [b[maxRow], b[col]];
    const pivot = A[col][col];
    if (Math.abs(pivot) < 1e-8) return null;
    for (let r = col + 1; r < n; r++) {
      const f = A[r][col] / pivot;
      for (let c = col; c < n; c++) A[r][c] -= f * A[col][c];
      b[r] -= f * b[col];
    }
  }
  const h = new Array(8).fill(0);
  for (let r = n - 1; r >= 0; r--) {
    let s = b[r];
    for (let c = r + 1; c < n; c++) s -= A[r][c] * h[c];
    h[r] = s / A[r][r];
  }
  return [...h, 1];
}

function findProjectedSlideQuad(imgData, gray, w, h, thresh) {
  const visited = new Uint8Array(w * h);
  const queue = new Int32Array(w * h);
  let bestPixels = null;
  let bestCount = 0;

  for (let idx = 0; idx < w * h; idx++) {
    if (visited[idx] || gray[idx] < thresh) continue;
    let head = 0, tail = 0;
    queue[tail++] = idx;
    visited[idx] = 1;
    const component = [];
    while (head < tail) {
      const cur = queue[head++];
      component.push(cur);
      const cx = cur % w;
      const cy = (cur - cx) / w;
      if (cx > 0 && !visited[cur - 1] && gray[cur - 1] >= thresh) {
        visited[cur - 1] = 1; queue[tail++] = cur - 1;
      }
      if (cx + 1 < w && !visited[cur + 1] && gray[cur + 1] >= thresh) {
        visited[cur + 1] = 1; queue[tail++] = cur + 1;
      }
      if (cy > 0 && !visited[cur - w] && gray[cur - w] >= thresh) {
        visited[cur - w] = 1; queue[tail++] = cur - w;
      }
      if (cy + 1 < h && !visited[cur + w] && gray[cur + w] >= thresh) {
        visited[cur + w] = 1; queue[tail++] = cur + w;
      }
    }
    if (component.length > bestCount) {
      bestCount = component.length;
      bestPixels = component;
    }
  }

  const coreRatio = bestCount / (w * h);
  if (!bestPixels || coreRatio < 0.08 || coreRatio > 0.94) {
    return null;
  }

  const mask = new Uint8Array(w * h);
  let minX = w, maxX = 0, minY = h, maxY = 0;
  for (const p of bestPixels) {
    mask[p] = 1;
    const x = p % w;
    const y = (p - x) / w;
    if (x < minX) minX = x;
    if (x > maxX) maxX = x;
    if (y < minY) minY = y;
    if (y > maxY) maxY = y;
  }

  let bgR = 0, bgG = 0, bgB = 0, bgLum = 0, bgCnt = 0;
  for (let y = 0; y < h; y += 2) {
    for (let x = 0; x < w; x += 2) {
      const p = y * w + x;
      if (mask[p] || gray[p] >= thresh) continue;
      if (y < Math.max(12, minY - 6) || x < Math.max(10, minX - 6) || x > Math.min(w - 10, maxX + 6)) {
        const off = p * 4;
        bgR += imgData[off];
        bgG += imgData[off + 1];
        bgB += imgData[off + 2];
        bgLum += gray[p];
        bgCnt++;
      }
    }
  }

  if (bgCnt >= 20) {
    bgR /= bgCnt; bgG /= bgCnt; bgB /= bgCnt; bgLum /= bgCnt;
    const coreH = Math.max(20, maxY - minY);
    const padX = Math.max(6, Math.round((maxX - minX) * 0.04));
    const maxExpandUp = Math.max(0, minY - Math.round(coreH * 0.35));
    const maxExpandDown = Math.min(h - 1, maxY + Math.round(coreH * 0.12));
    const boundL = Math.max(0, minX - padX);
    const boundR = Math.min(w - 1, maxX + padX);

    let qHead = 0, qTail = 0;
    for (const p of bestPixels) {
      const x = p % w;
      const y = (p - x) / w;
      if (y <= minY + 4 || y >= maxY - 2 || x <= minX + 2 || x >= maxX - 2) {
        queue[qTail++] = p;
      }
    }
    const isScreenHeaderPixel = (np) => {
      const off = np * 4;
      const lum = gray[np];
      if (lum >= thresh * 0.85) return true;
      const colorDiff =
        Math.abs(imgData[off] - bgR) +
        Math.abs(imgData[off + 1] - bgG) +
        Math.abs(imgData[off + 2] - bgB);
      return colorDiff > 32 && lum >= bgLum + 6;
    };

    while (qHead < qTail) {
      const cur = queue[qHead++];
      const cx = cur % w;
      const cy = (cur - cx) / w;
      const neighbors = [];
      if (cx > boundL) neighbors.push(cur - 1);
      if (cx < boundR) neighbors.push(cur + 1);
      if (cy > maxExpandUp) neighbors.push(cur - w);
      if (cy < maxExpandDown) neighbors.push(cur + w);
      for (const np of neighbors) {
        if (!mask[np] && isScreenHeaderPixel(np)) {
          mask[np] = 1;
          queue[qTail++] = np;
        }
      }
    }
  }

  let totalArea = 0;
  let tl = [w, h], tr = [0, h], br = [0, 0], bl = [w, 0];
  let minSum = 1e9, maxSum = -1e9, minDiff = 1e9, maxDiff = -1e9;
  for (let y = 0; y < h; y++) {
    let rowFirst = -1, rowLast = -1;
    const rowOff = y * w;
    for (let x = 0; x < w; x++) {
      if (mask[rowOff + x]) {
        totalArea++;
        if (rowFirst < 0) rowFirst = x;
        rowLast = x;
      }
    }
    if (rowFirst < 0) continue;
    for (const [px, py] of [[rowFirst, y], [rowLast, y]]) {
      const s = px + py;
      const d = px - py;
      if (s < minSum) { minSum = s; tl = [px, py]; }
      if (s > maxSum) { maxSum = s; br = [px, py]; }
      if (d > maxDiff) { maxDiff = d; tr = [px, py]; }
      if (d < minDiff) { minDiff = d; bl = [px, py]; }
    }
  }

  const areaRatio = totalArea / (w * h);
  if (areaRatio > 0.94) return null;

  const polyArea = 0.5 * Math.abs(
    tl[0] * tr[1] - tr[0] * tl[1] +
    tr[0] * br[1] - br[0] * tr[1] +
    br[0] * bl[1] - bl[0] * br[1] +
    bl[0] * tl[1] - tl[0] * bl[1]
  );
  if (polyArea < totalArea * 0.72) return null;

  const cx = (tl[0] + tr[0] + br[0] + bl[0]) / 4;
  const cy = (tl[1] + tr[1] + br[1] + bl[1]) / 4;
  const insetQuad = [tl, tr, br, bl].map(([qx, qy]) => [
    qx + (cx - qx) * 0.015,
    qy + (cy - qy) * 0.015,
  ]);

  return {
    quad: insetQuad,
    quadNorm: insetQuad.map(([qx, qy]) => [qx / w, qy / h]),
  };
}

function enhanceSlideContrastPixels(data, len) {
  // 对昏暗发灰的教室投影截图做分位数直方图拉伸：压实暗字、提亮灰底
  const hist = new Int32Array(256);
  for (let i = 0; i < len; i += 4) {
    const lum = Math.min(255, Math.max(0, Math.round(0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2])));
    hist[lum]++;
  }
  const total = len / 4;
  let low = 0, high = 255, acc = 0;
  for (let i = 0; i < 256; i++) {
    acc += hist[i];
    if (acc >= total * 0.025) { low = i; break; }
  }
  acc = 0;
  for (let i = 255; i >= 0; i--) {
    acc += hist[i];
    if (acc >= total * 0.05) { high = i; break; }
  }
  const span = Math.max(40, high - low);
  const scale = 255.0 / span;
  for (let i = 0; i < len; i += 4) {
    for (let c = 0; c < 3; c++) {
      let v = (data[i + c] - low) * scale;
      // 温和提亮中灰，强化黑字与白底边界感
      v = v < 0 ? 0 : (v > 255 ? 255 : v);
      const norm = v / 255.0;
      const curved = norm > 0.58 ? Math.min(1, norm * 1.07) : Math.max(0, norm * 0.94);
      data[i + c] = Math.round(curved * 255);
    }
  }
}

function warpCanvasWithQuad(origCanvas, quadPx, enhanceContrast = false) {
  const topW = Math.hypot(quadPx[1][0] - quadPx[0][0], quadPx[1][1] - quadPx[0][1]);
  const botW = Math.hypot(quadPx[2][0] - quadPx[3][0], quadPx[2][1] - quadPx[3][1]);
  const leftH = Math.hypot(quadPx[3][0] - quadPx[0][0], quadPx[3][1] - quadPx[0][1]);
  const rightH = Math.hypot(quadPx[2][0] - quadPx[1][0], quadPx[2][1] - quadPx[1][1]);
  const outW = Math.min(960, Math.max(320, Math.round((topW + botW) / 2)));
  const outH = Math.min(720, Math.max(200, Math.round((leftH + rightH) / 2)));
  const aspect = outW / outH;
  if (aspect < 0.55 || aspect > 3.1) return null;

  const dstPts = [[0, 0], [outW - 1, 0], [outW - 1, outH - 1], [0, outH - 1]];
  const H = solveHomography(quadPx, dstPts);
  if (!H) return null;

  const oW = origCanvas.width;
  const oH = origCanvas.height;
  const origCtx = origCanvas.getContext("2d");
  const srcPixels = origCtx.getImageData(0, 0, oW, oH).data;
  const outCanvas = document.createElement("canvas");
  outCanvas.width = outW;
  outCanvas.height = outH;
  const outCtx = outCanvas.getContext("2d");
  const outData = outCtx.createImageData(outW, outH);
  const dst = outData.data;

  for (let v = 0; v < outH; v++) {
    for (let u = 0; u < outW; u++) {
      const denom = H[6] * u + H[7] * v + H[8];
      const x = (H[0] * u + H[1] * v + H[2]) / denom;
      const y = (H[3] * u + H[4] * v + H[5]) / denom;
      const di = (v * outW + u) * 4;
      if (x >= 0 && x < oW - 1 && y >= 0 && y < oH - 1) {
        const x0 = x | 0, y0 = y | 0;
        const fx = x - x0, fy = y - y0;
        const i00 = (y0 * oW + x0) * 4;
        const i10 = i00 + 4;
        const i01 = i00 + oW * 4;
        const i11 = i01 + 4;
        for (let c = 0; c < 3; c++) {
          const top = srcPixels[i00 + c] * (1 - fx) + srcPixels[i10 + c] * fx;
          const bot = srcPixels[i01 + c] * (1 - fx) + srcPixels[i11 + c] * fx;
          dst[di + c] = Math.round(top * (1 - fy) + bot * fy);
        }
        dst[di + 3] = 255;
      } else {
        dst[di] = 250; dst[di + 1] = 250; dst[di + 2] = 248; dst[di + 3] = 255;
      }
    }
  }
  if (enhanceContrast) {
    enhanceSlideContrastPixels(dst, dst.length);
  }
  outCtx.putImageData(outData, 0, 0);
  return outCanvas.toDataURL("image/jpeg", 0.84);
}

export async function autoCropSlideFromImage(imgElement, shouldAutoCrop = true) {
  const t0 = performance.now();
  const srcW = imgElement.naturalWidth || imgElement.width || 960;
  const srcH = imgElement.naturalHeight || imgElement.height || 540;

  const origScale = Math.min(1, 1080 / Math.max(srcW, srcH));
  const origCanvas = document.createElement("canvas");
  origCanvas.width = Math.max(1, Math.round(srcW * origScale));
  origCanvas.height = Math.max(1, Math.round(srcH * origScale));
  const origCtx = origCanvas.getContext("2d");
  origCtx.drawImage(imgElement, 0, 0, origCanvas.width, origCanvas.height);
  const originalDataUrl = origCanvas.toDataURL("image/jpeg", 0.80);
  const defaultQuadNorm = [[0.04, 0.04], [0.96, 0.04], [0.96, 0.96], [0.04, 0.96]];

  if (!shouldAutoCrop) {
    return {
      croppedDataUrl: originalDataUrl,
      originalDataUrl,
      didCrop: false,
      quadNorm: defaultQuadNorm,
      elapsedMs: Math.round(performance.now() - t0),
    };
  }

  const anaW = 320;
  const anaH = Math.max(120, Math.round((origCanvas.height / origCanvas.width) * anaW));
  const anaCanvas = document.createElement("canvas");
  anaCanvas.width = anaW;
  anaCanvas.height = anaH;
  const anaCtx = anaCanvas.getContext("2d");
  anaCtx.drawImage(origCanvas, 0, 0, anaW, anaH);
  const imgData = anaCtx.getImageData(0, 0, anaW, anaH).data;

  const gray = new Uint8Array(anaW * anaH);
  const hist = new Int32Array(256);
  for (let i = 0, p = 0; i < imgData.length; i += 4, p++) {
    const lum = Math.round(0.299 * imgData[i] + 0.587 * imgData[i + 1] + 0.114 * imgData[i + 2]);
    gray[p] = lum;
    hist[lum]++;
  }
  const thresh = Math.max(110, computeOtsuThreshold(hist, anaW * anaH));
  const found = findProjectedSlideQuad(imgData, gray, anaW, anaH, thresh);
  if (!found) {
    return {
      croppedDataUrl: originalDataUrl,
      originalDataUrl,
      didCrop: false,
      quadNorm: defaultQuadNorm,
      elapsedMs: Math.round(performance.now() - t0),
    };
  }

  const quadPx = found.quad.map(([x, y]) => [x * (origCanvas.width / anaW), y * (origCanvas.height / anaH)]);
  const warpedUrl = warpCanvasWithQuad(origCanvas, quadPx, false);
  if (!warpedUrl) {
    return {
      croppedDataUrl: originalDataUrl,
      originalDataUrl,
      didCrop: false,
      quadNorm: defaultQuadNorm,
      elapsedMs: Math.round(performance.now() - t0),
    };
  }

  return {
    croppedDataUrl: warpedUrl,
    originalDataUrl,
    didCrop: true,
    quadNorm: found.quadNorm,
    elapsedMs: Math.round(performance.now() - t0),
  };
}

export function warpSlideWithCustomQuad(originalDataUrl, quadNorm, enhanceContrast = false) {
  return new Promise((resolve, reject) => {
    const t0 = performance.now();
    const img = new Image();
    img.onload = () => {
      const c = document.createElement("canvas");
      c.width = img.naturalWidth || img.width || 960;
      c.height = img.naturalHeight || img.height || 540;
      const ctx = c.getContext("2d");
      ctx.drawImage(img, 0, 0, c.width, c.height);
      const pts = (quadNorm || [[0, 0], [1, 0], [1, 1], [0, 1]]).map(([nx, ny]) => [
        Math.max(0, Math.min(c.width - 1, nx * c.width)),
        Math.max(0, Math.min(c.height - 1, ny * c.height)),
      ]);
      const dataUrl = warpCanvasWithQuad(c, pts, enhanceContrast) || originalDataUrl;
      resolve({ dataUrl, elapsedMs: Math.round(performance.now() - t0) });
    };
    img.onerror = () => reject(new Error("原图解码失败"));
    img.src = originalDataUrl;
  });
}
