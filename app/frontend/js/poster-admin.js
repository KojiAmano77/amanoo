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
            <button class="sbtn primary" data-act="group">グループ分け</button>
            ${e.groups.length ? `<button class="sbtn primary" data-act="groupedit">組を地図で調整</button>` : ""}
            ${e.board_count ? `<button class="sbtn primary" data-act="export" title="写真を撮った掲示板は、撮った場所（掲示板の目の前）の座標にして書き出します。マイマップに戻せます">位置を更新したKMZを書き出す</button>` : ""}` : ""}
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

  // ------------------------------------------------------------ 組を地図で調整
  let geMap = null, geLayer = null, geElection = null, geBoards = [], geFocus = 0;
  const geMarkers = {};
  const fieldOf = (b, key) => ((b.fields || []).find(f => f.key === key) || {}).value || "";

  async function openGroupEditor(e) {
    geElection = e.id;
    geFocus = 0;
    $("geTitle").textContent = `組を地図で調整：${e.name}`;
    $("groupEditor").classList.remove("hidden");
    const data = await fetch(`/api/poster/t/${encodeURIComponent(e.token)}`, { cache: "no-store" }).then(r => r.json());
    geBoards = data.boards;
    if (!geMap) {
      geMap = L.map("geMap", { maxZoom: 19 });
      const gsi = '<a href="https://maps.gsi.go.jp/development/ichiran.html" target="_blank">国土地理院</a>';
      const bases = {
        "地理院地図": L.tileLayer("https://cyberjapandata.gsi.go.jp/xyz/std/{z}/{x}/{y}.png", { maxZoom: 19, maxNativeZoom: 18, attribution: gsi }),
        "航空写真": L.tileLayer("https://cyberjapandata.gsi.go.jp/xyz/seamlessphoto/{z}/{x}/{y}.jpg", { maxZoom: 19, maxNativeZoom: 18, attribution: gsi }),
      };
      bases["地理院地図"].addTo(geMap);
      L.control.layers(bases, null, { collapsed: false }).addTo(geMap);
      geLayer = L.layerGroup().addTo(geMap);
      geMap.on("popupopen", ev => {
        ev.popup.getElement().querySelectorAll("[data-setgroup]").forEach(btn => {
          btn.onclick = () => setGroup(Number(btn.dataset.board), btn.dataset.setgroup ? Number(btn.dataset.setgroup) : null);
        });
      });
    }
    drawGroupEditor(true);
    $("groupEditor").scrollIntoView({ behavior: "smooth", block: "start" });
    setTimeout(() => geMap.invalidateSize(), 100);
  }

  function groupCount() {
    return Math.max(0, ...geBoards.map(b => b.group || 0));
  }

  function markerStyle(b) {
    const dim = geFocus && b.group !== geFocus;
    return {
      radius: dim ? 5 : 9, weight: 2, color: "#fff",
      fillColor: b.group ? gColor(b.group) : "#9e9e9e",
      fillOpacity: dim ? 0.3 : 1, opacity: dim ? 0.3 : 1,
    };
  }

  function popupHtml(b) {
    const n = groupCount();
    const buttons = Array.from({ length: n }, (_, i) => i + 1).map(g => `
      <button class="ge-btn${b.group === g ? " current" : ""}" style="background:${gColor(g)}" data-board="${b.id}" data-setgroup="${g}">${g}</button>`).join("");
    return `<b>No.${esc(b.number)}</b> ${esc(fieldOf(b, "ヒント") || b.name)}
      <div class="meta">${esc(fieldOf(b, "住所"))}</div>
      <div style="margin:6px 0 4px">今：<b>${b.group ? `${b.group}組` : "組なし"}</b>　→ 変える組を選ぶ</div>
      <div class="ge-btns">${buttons}
        <button class="ge-btn none${b.group ? "" : " current"}" data-board="${b.id}" data-setgroup="">組なし</button></div>`;
  }

  function drawGroupEditor(fit) {
    geLayer.clearLayers();
    const ordered = [...geBoards.filter(b => geFocus && b.group !== geFocus), ...geBoards.filter(b => !geFocus || b.group === geFocus)];
    ordered.forEach(b => {
      const m = L.circleMarker([b.lat, b.lon], markerStyle(b))
        .bindPopup(() => popupHtml(b))
        .bindTooltip(esc(b.number), { direction: "top" })
        .addTo(geLayer);
      geMarkers[b.id] = m;
    });
    if (fit && geBoards.length) geMap.fitBounds(L.latLngBounds(geBoards.map(b => [b.lat, b.lon])), { padding: [20, 20] });
    drawGeLegend();
  }

  // 凡例の組を押すと、その組だけを目立たせる（離れた場所に混ざった掲示板を見つけやすくする）
  function drawGeLegend() {
    const n = groupCount();
    const chips = Array.from({ length: n }, (_, i) => i + 1).map(g => {
      const count = geBoards.filter(b => b.group === g).length;
      return `<button class="ge-chip${geFocus && geFocus !== g ? " dim" : ""}${geFocus === g ? " on" : ""}" data-focus="${g}">
        <span class="gchip" style="background:${gColor(g)}">${g}組</span> ${count}</button>`;
    }).join("");
    const none = geBoards.filter(b => !b.group).length;
    $("geLegend").innerHTML = `${chips}${none ? `<span class="far">組なし ${none}</span>` : ""}
      <span class="meta">（組を押すとその組だけ目立たせます。もう一度押すと元に戻ります）</span>`;
  }
  $("geLegend").addEventListener("click", ev => {
    const chip = ev.target.closest("[data-focus]");
    if (!chip) return;
    const g = Number(chip.dataset.focus);
    geFocus = geFocus === g ? 0 : g;
    drawGroupEditor(false);
  });

  async function setGroup(boardId, group) {
    try {
      await api(`/api/poster/boards/${boardId}/group`, { method: "PUT", json: { group } });
      const b = geBoards.find(x => x.id === boardId);
      b.group = group;
      geMap.closePopup();
      drawGroupEditor(false);
      toast(`No.${b.number} を ${group ? `${group}組` : "組なし"} にしました`);
      load();   // 選挙の欄の組ごとの進捗を更新
    } catch (err) { toast(err.message); }
  }

  $("geClose").onclick = () => {
    $("groupEditor").classList.add("hidden");
    geElection = null;
  };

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
        if (e.groups.length && !confirm("今のグループ分けは上書きされます（地図で手直しした分も元に戻ります）。報告用ページで担当の組を選んでいる人は、組の中身が変わります。よろしいですか？")) return;
        await api(`/api/poster/elections/${e.id}/groups`, { method: "POST", json: { count } });
        toast(count ? `${count}グループに分けました` : "グループ分けを解除しました");
        await load();
        if (geElection === e.id) openGroupEditor(elections.find(x => x.id === e.id));
      } else if (act === "export") {
        // 写真の位置で精度を上げた掲示板の一覧（投票区・住所・ヒントなど元の項目はそのまま）
        btn.disabled = true;
        try {
          const res = await fetch(`/api/poster/elections/${e.id}/export.kmz`, { headers: { Authorization: `Bearer ${token}` }, cache: "no-store" });
          if (!res.ok) {
            const j = await res.json().catch(() => ({}));
            throw new Error(typeof j.detail === "string" ? j.detail : `エラー ${res.status}`);
          }
          const name = decodeURIComponent((res.headers.get("Content-Disposition") || "").match(/filename\*=UTF-8''([^;]+)/)?.[1] || "poster_boards.kmz");
          const sum = JSON.parse(decodeURIComponent(res.headers.get("X-Export-Summary") || "%7B%7D"));
          const a = document.createElement("a");
          a.href = URL.createObjectURL(await res.blob());
          a.download = name;
          document.body.appendChild(a);
          a.click();
          a.remove();
          setTimeout(() => URL.revokeObjectURL(a.href), 10000);
          toast(`書き出しました。全${sum.total}か所のうち、写真の位置に更新 ${sum.updated}か所・`
            + `写真はあるが元のまま ${sum.skipped}か所（GPSの誤差が大きい等）・写真なし ${sum.no_photo}か所`, 9000);
        } finally { btn.disabled = false; }
      } else if (act === "groupedit") {
        openGroupEditor(e);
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
