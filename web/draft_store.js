/**
 * LectureLens 浏览器 IndexedDB 防关退自动草稿缓存层。
 *
 * 为什么用 IndexedDB 而不是 localStorage？
 * - localStorage 只有 5MB 上限，拍 3 张教室 PPT 照片就会触发 QuotaExceededError；
 * - IndexedDB 在 iOS Safari / Android Chrome 上均可稳定存储数百 MB 图文笔记，
 *   确保用户误关浏览器、切微信被杀后台、或安卓调原生相机触发页面刷新后，仍能 100% 恢复整堂课进度。
 */

const DB_NAME = "lecturelens_drafts_v1";
const DB_VERSION = 1;
const STORE_NAME = "drafts";
const ACTIVE_KEY = "active_live_note";

let _dbPromise = null;

function openDraftDb() {
  if (typeof indexedDB === "undefined") {
    return Promise.resolve(null);
  }
  if (_dbPromise) return _dbPromise;
  _dbPromise = new Promise((resolve) => {
    try {
      const req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(STORE_NAME)) {
          db.createObjectStore(STORE_NAME, { keyPath: "key" });
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => resolve(null);
    } catch {
      resolve(null);
    }
  });
  return _dbPromise;
}

export async function saveActiveDraft(snapshot) {
  const db = await openDraftDb();
  if (!db) return false;
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).put({
        key: ACTIVE_KEY,
        updatedAt: Date.now(),
        ...snapshot,
      });
      tx.oncomplete = () => resolve(true);
      tx.onerror = () => resolve(false);
    } catch {
      resolve(false);
    }
  });
}

export async function loadActiveDraft() {
  const db = await openDraftDb();
  if (!db) return null;
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(STORE_NAME, "readonly");
      const req = tx.objectStore(STORE_NAME).get(ACTIVE_KEY);
      req.onsuccess = () => resolve(req.result || null);
      req.onerror = () => resolve(null);
    } catch {
      resolve(null);
    }
  });
}

export async function clearActiveDraft() {
  const db = await openDraftDb();
  if (!db) return false;
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).delete(ACTIVE_KEY);
      tx.oncomplete = () => resolve(true);
      tx.onerror = () => resolve(false);
    } catch {
      resolve(false);
    }
  });
}
