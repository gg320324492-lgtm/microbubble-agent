// 在会议页面 DevTools Console 执行：导出 IndexedDB 中 meeting 278 的本地录音 chunks。
// 只读取本地 microbubble_recorder 数据库并下载一个 webm 文件，不调用后端、不改数据。
(async () => {
  const MEETING_ID = 278;
  const open = indexedDB.open('microbubble_recorder');
  const db = await new Promise((resolve, reject) => {
    open.onsuccess = () => resolve(open.result);
    open.onerror = () => reject(open.error);
  });
  if (!db.objectStoreNames.contains('chunks')) {
    console.error('NO chunks store; stores=', [...db.objectStoreNames]);
    return;
  }
  const tx = db.transaction('chunks', 'readonly');
  const store = tx.objectStore('chunks');
  const rows = await new Promise((resolve, reject) => {
    const idx = store.index('by_meeting');
    const req = idx.getAll(MEETING_ID);
    req.onsuccess = () => resolve(req.result || []);
    req.onerror = () => reject(req.error);
  });
  rows.sort((a, b) => (a.chunk_index ?? a.index ?? 0) - (b.chunk_index ?? b.index ?? 0));
  console.log('chunks found:', rows.length, rows.slice(0, 3).map(r => ({
    id: r.id, index: r.chunk_index ?? r.index,
    type: r.blob && r.blob.type, size: r.blob && r.blob.size,
    uploaded: r.uploaded
  })));
  if (!rows.length) return;
  const parts = rows.map(r => r.blob || r.chunk || r.data).filter(Boolean);
  const blob = new Blob(parts, { type: (parts[0] && parts[0].type) || 'audio/webm' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `meeting-${MEETING_ID}-recovered.webm`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
  console.log('downloaded bytes:', blob.size);
})();
