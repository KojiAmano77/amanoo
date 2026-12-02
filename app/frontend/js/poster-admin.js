// 選挙ポスター貼りの管理ページ（/poster）。活動記録マップと同じログインを使う
(() => {
  const token = localStorage.getItem("access_token");
  if (!token) { location.href = "/login"; return; }

  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmtTime = iso => (iso ? new Date(iso).toLocaleString("ja-JP", { month: "numeric", day: "numeric", hour: "numeric", minute: "2-digit" }) : "");
  const FAR_M = 100;
  // 報告ページ（poster.js）と同じ色の並び
  const GROUP_COLORS = ["#e6194b", "#3cb44b", "#4363d8", "#f58231", "#911eb4", "#42d4f4", "#f032e6", "#9a6324",
    "#808000", "#000075", "#469990", "#800000", "#bfef45", "#dcbeff", "#ffe119", "#fabed4", "#aaffc3", "#ffd8b1", "#a9a9a9", "#000000"];
  const gColor = g => GROUP_COLORS[(g - 1) % GROUP_COLORS.length];

  let canManage = false, canDelete = false;
  let elections = [];
  let importTarget = null;
  const openPhotos = new Set();
  const onlyUnassigned = new Set();   // 写真一覧を「未仕分け」だけに絞っている選挙

  let toastTimer = null;
  function toast(msg, ms = 3000) {
    $("toast").textContent = msg;
    $("toast").classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => $("toast").classList.add("hidden"), ms);
  }

  async function api(url, options = {}) {
    const headers = { Authorization: `Bearer ${token}`, ...(options.headers || {}) };
    if (options.json !== undefined) {
      headers["Content-Type"] = "application/json";
      options = { ...options, body: JSON.stringify(options.json) };
    }
    const res = await fetch(url, { ...options, headers });
    if (res.status === 401) {
      localStorage.removeItem("access_token");
      location.href = "/login";
      throw new Error("Unauthorized");
    }
    if (!res.ok) {
      const j = await res.json().catch(() => ({}));
      throw new Error(typeof j.detail === "string" ? j.detail : `エラー ${res.status}`);
    }
    return res.status === 204 ? null : res.json();
  }

  const reportUrl = e => `${location.origin}/poster/${e.token}`;

  async function load() {
    const data = await api("/api/poster/elections");
    canManage = data.can_manage;
    canDelete = data.can_delete;
    elections = data.elections;
    $("newCard").classList.toggle("hidden", !canManage);
    render();
  }

  function render() {
    if (!elections.length) {
      $("elections").innerHTML = `<div class="card meta">${canManage ? "まだ選挙がありません。上で追加してください。" : "まだ選挙が登録されていません。"}</div>`;
      return;
    }
    $("elections").innerHTML = elections.map(e => {
      const pct = e.board_count ? Math.round((e.done_count / e.board_count) * 100) : 0;
      return `<div class="card" data-id="${e.id}">
        <h2>${esc(e.name)} <span class="badge ${e.is_active ? "on" : ""}">${e.is_active ? "受付中" : "受付終了"}</span></h2>
        <div class="meta">掲示板 ${e.board_count} か所 ／ 完了 <b>${e.done_count}</b>（${pct}%）</div>
        ${e.groups.length ? `<div class="group-progress">${e.groups.map(g => `
          <span class="gp"><span class="gchip" style="background:${gColor(g.group)}">${g.group}組</span> ${g.done}/${g.total}</span>`).join("")}
          ${e.groups.reduce((s, g) => s + g.total, 0) < e.board_count
            ? `<span class="gp far">組なし ${e.board_count - e.groups.reduce((s, g) => s + g.total, 0)}か所（もう一度グループ分けしてください）</span>` : ""}
        </div>` : ""}
        ${e.unassigned_count ? `<button class="unassigned-alert" data-act="unassigned">
          ⚠ 未仕分けの写真 <b>${e.unassigned_count}</b> 枚（掲示板が選ばれていません）→ 仕分ける</button>` : ""}
        <div class="url-row">
          <input type="text" readonly value="${esc(reportUrl(e))}">
          <button class="sbtn" data-act="copy">コピー</button>
          <a class="sbtn" href="/poster/${encodeURIComponent(e.token)}" target="_blank">開く</a>
        </div>
        <div class="actions">
          ${canManage ? `<button class="sbtn primary" data-act="import">KML/KMZを取り込む</button>
            <button class="sbtn primary" data-act="group">グループ分け</button>` : ""}
          <button class="sbtn" data-act="photos">${openPhotos.has(e.id) ? "写真を閉じる" : "写真を見る"}</button>
          ${canManage ? `
            <button class="sbtn" data-act="toggle">${e.is_active ? "受付を終了" : "受付を再開"}</button>
            <button class="sbtn" data-act="rename">名前を変更</button>
            <button class="sbtn" data-act="retoken">URLを作り直す</button>` : ""}
          ${canDelete ? `<button class="sbtn danger" data-act="delete">削除</button>` : ""}
        </div>
        <div class="photos" id="photos-${e.id}"></div>
      </div>`;
    }).join("");
    openPhotos.forEach(id => loadPhotos(id));
  }

  async function loadPhotos(id) {
    const e = elections.find(x => x.id === id);
    const box = $(`photos-${id}`);
    if (!e || !box) return;
    box.innerHTML = '<div class="meta">読み込み中…</div>';
    const [allPhotos, report] = await Promise.all([
      api(`/api/poster/elections/${id}/photos`),
      fetch(`/api/poster/t/${encodeURIComponent(e.token)}`).then(r => r.json()),
    ]);
    const filtered = onlyUnassigned.has(id);
    const photos = filtered ? allPhotos.filter(p => p.board_id == null) : allPhotos;
    const head = filtered
      ? `<div class="photo-head">未仕分けの写真だけを表示しています。写真の住所を見て、下の欄で掲示板を選んでください。
           <button class="sbtn" data-act="showall">すべての写真を表示</button></div>`
      : "";
    if (!photos.length) {
      box.innerHTML = head + `<div class="meta" style="margin-top:10px">${filtered ? "未仕分けの写真はありません。" : "まだ写真はありません。"}</div>`;
      return;
    }
    const options = report.boards.map(b => `<option value="${b.id}">No.${esc(b.number)} ${esc(b.name)}</option>`).join("");
    box.innerHTML = head + `<div class="photo-grid">${photos.map(p => {
      const src = `/api/poster/t/${encodeURIComponent(e.token)}/photos/${p.id}.jpg`;
      const far = p.distance_m != null && p.distance_m > FAR_M;
      return `<div class="ph" data-photo="${p.id}">
        <a href="${src}" target="_blank"><img src="${src}" loading="lazy"></a>
        <div class="info">
          <div>${p.board_number ? `<b>No.${esc(p.board_number)}</b>` : '<span class="far">掲示板なし</span>'}
            ${p.distance_m != null ? `<span class="${far ? "far" : ""}">（${Math.round(p.distance_m)}m）</span>` : ""}</div>
          <div>${esc(p.reporter)} ${fmtTime(p.created_at)}</div>
          <div class="meta">${esc(p.address || "")}</div>
          ${canManage ? `<select data-act="reassign">
              <option value="">（掲示板なし）</option>${options}
            </select>
            <button class="sbtn danger" data-act="delphoto" style="margin-top:4px;width:100%">写真を削除</button>` : ""}
        </div>
      </div>`;
    }).join("")}</div>`;
    photos.forEach(p => {
      const sel = box.querySelector(`[data-photo="${p.id}"] select`);
      if (sel) sel.value = p.board_id ?? "";
    });
  }

  $("createBtn").onclick = async () => {
    const name = $("newName").value.trim();
    if (!name) { $("newName").focus(); return; }
    try {
      await api("/api/poster/elections", { method: "POST", json: { name } });
      $("newName").value = "";
      toast("追加しました。続けてKML/KMZを取り込んでください。");
      load();
    } catch (err) { toast(err.message); }
  };

  $("elections").addEventListener("click", async ev => {
    const btn = ev.target.closest("[data-act]");
    if (!btn || btn.tagName === "SELECT") return;
    const card = btn.closest("[data-id]");
    const e = elections.find(x => x.id === Number(card.dataset.id));
    const act = btn.dataset.act;
    try {
      if (act === "copy") {
        const input = card.querySelector(".url-row input");
        try { await navigator.clipboard.writeText(input.value); } catch (_) { input.select(); document.execCommand("copy"); }
        toast("報告用URLをコピーしました");
      } else if (act === "import") {
        importTarget = e.id;
        $("kmlFile").value = "";
        $("kmlFile").click();
      } else if (act === "group") {
        if (!e.board_count) { toast("先にKML/KMZを取り込んでください"); return; }
        const current = e.groups.length || 10;
        const ans = prompt("いくつのグループに分けますか？（距離の近い掲示板どうしでまとめ、各組の数がほぼ同じになるようにします。0 で解除）", String(current));
        if (ans === null) return;
        const count = parseInt(ans, 10);
        if (!(count >= 0 && count <= 20)) { toast("0〜20の数を入れてください"); return; }
        if (e.groups.length && !confirm("今のグループ分けは上書きされます。報告用ページで担当の組を選んでいる人は、組の中身が変わります。よろしいですか？")) return;
        await api(`/api/poster/elections/${e.id}/groups`, { method: "POST", json: { count } });
        toast(count ? `${count}グループに分けました` : "グループ分けを解除しました");
        load();
      } else if (act === "photos") {
        if (openPhotos.has(e.id)) openPhotos.delete(e.id); else openPhotos.add(e.id);
        onlyUnassigned.delete(e.id);
        render();
      } else if (act === "unassigned") {
        openPhotos.add(e.id);
        onlyUnassigned.add(e.id);
        render();
        card.querySelector(".photos").scrollIntoView({ behavior: "smooth", block: "start" });
      } else if (act === "showall") {
        onlyUnassigned.delete(e.id);
        loadPhotos(e.id);
      } else if (act === "toggle") {
        await api(`/api/poster/elections/${e.id}`, { method: "PUT", json: { is_active: !e.is_active } });
        load();
      } else if (act === "rename") {
        const name = prompt("選挙名", e.name);
        if (name && name.trim()) { await api(`/api/poster/elections/${e.id}`, { method: "PUT", json: { name } }); load(); }
      } else if (act === "retoken") {
        if (!confirm("報告用URLを作り直します。今までのURLは使えなくなり、新しいURLを配り直す必要があります。よろしいですか？")) return;
        await api(`/api/poster/elections/${e.id}/reset-token`, { method: "POST" });
        toast("URLを作り直しました");
        load();
      } else if (act === "delete") {
        if (!confirm(`「${e.name}」を削除します。掲示板と写真もすべて消え、元に戻せません。よろしいですか？`)) return;
        await api(`/api/poster/elections/${e.id}`, { method: "DELETE" });
        openPhotos.delete(e.id);
        load();
      } else if (act === "delphoto") {
        if (!confirm("この写真を削除しますか？（掲示板の完了も取り消されます）")) return;
        await api(`/api/poster/photos/${btn.closest("[data-photo]").dataset.photo}`, { method: "DELETE" });
        load();
      }
    } catch (err) { toast(err.message); }
  });

  $("elections").addEventListener("change", async ev => {
    const sel = ev.target.closest('select[data-act="reassign"]');
    if (!sel) return;
    const photoId = sel.closest("[data-photo]").dataset.photo;
    try {
      await api(`/api/poster/photos/${photoId}`, { method: "PUT", json: { board_id: sel.value ? Number(sel.value) : null } });
      toast("掲示板を付け替えました");
      load();
    } catch (err) { toast(err.message); }
  });

  $("kmlFile").onchange = async () => {
    const file = $("kmlFile").files[0];
    if (!file || importTarget == null) return;
    const fd = new FormData();
    fd.append("file", file);
    toast("取り込み中…", 60000);
    try {
      const r = await api(`/api/poster/elections/${importTarget}/boards`, { method: "POST", body: fd });
      const kept = r.kept ? `、写真があるため残した地点 ${r.kept}` : "";
      toast(`取り込みました：追加 ${r.added}、更新 ${r.updated}、削除 ${r.removed}${kept}`, 6000);
      load();
    } catch (err) { toast(err.message, 6000); }
  };

  load().catch(err => toast(err.message));
})();
