(function () {
    const DB_NAME = 'otv_tool_handoff';
    const STORE_NAME = 'pending_files';
    const KEY = 'latest';

    function openDb() {
        return new Promise((resolve, reject) => {
            const req = indexedDB.open(DB_NAME, 1);
            req.onupgradeneeded = () => {
                if (!req.result.objectStoreNames.contains(STORE_NAME)) {
                    req.result.createObjectStore(STORE_NAME);
                }
            };
            req.onsuccess = () => resolve(req.result);
            req.onerror = () => reject(req.error);
        });
    }

    window.shareBlobViaOneTimeView = async function (blob, filename) {
        if (!blob) return;
        const db = await openDb();
        await new Promise((resolve, reject) => {
            const tx = db.transaction(STORE_NAME, 'readwrite');
            tx.objectStore(STORE_NAME).put({
                blob,
                name: filename || 'image.png',
                type: blob.type || 'image/png',
                ts: Date.now()
            }, KEY);
            tx.oncomplete = () => resolve();
            tx.onerror = () => reject(tx.error);
        });
        window.location.href = '/create?from=tool&type=image';
    };

    window.consumeToolHandoffFile = async function () {
        const db = await openDb();
        const item = await new Promise((resolve, reject) => {
            const tx = db.transaction(STORE_NAME, 'readwrite');
            const store = tx.objectStore(STORE_NAME);
            const getReq = store.get(KEY);
            getReq.onsuccess = () => {
                const val = getReq.result;
                store.delete(KEY);
                resolve(val || null);
            };
            getReq.onerror = () => reject(getReq.error);
        });
        if (!item || !item.blob) return null;
        return new File([item.blob], item.name, { type: item.type || 'image/png' });
    };
})();
